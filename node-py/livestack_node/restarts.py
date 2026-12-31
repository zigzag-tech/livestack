"""Standing restart requests: "restart when you are done with this" (openspec restart-when-done).

`safe_restart.py` refuses while a job holds a card, and whoever wants the restart then has to
watch for a gap. On zz-whitby (2026-12-30) the gap came once and the next training of the same
series took the card first. Here the broker keeps the request and acts on it:

* ``waiting``: nothing changes. New work is taken as usual. `waits_for` names the work that ran
  when the round began.
* ``holding``: that work has ended, and no new work starts. The step that finds it ended and the
  step that lets the next job in are one step (`Keeper.gate`, under `HostBroker.entry`), so the
  next job cannot slip in between. Work that began meanwhile is left to finish, for `hold_s` at
  most. The services that stop with the broker take no new callers either (`_close_linked`). If it does not, the hold is lifted and a new round begins after a pause.
* ``restarting``, then ``verifying`` in the process that starts next.
* ended: ``done``, ``failed``, ``expired``, ``cancelled``.

A request is no drain state. It has its own file and its own endpoint, and opens an ordinary drain
when its moment comes. The facades read `drains.json` and refuse service on a state they do not
know, and a broker from before this would take ``{"when": "idle"}`` on `/yakgrid/drain` for a
drain that begins at once.

    python -m livestack_node.restarts ask --why "new release" [--service yakgrid-image]
    python -m livestack_node.restarts list | cancel ID | wanted
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from typing import Callable, Dict, List, Optional
from urllib.parse import urlsplit

OPEN = ("waiting", "holding", "restarting", "verifying")
KEEP = 20
EXPIRES_S = 86400.0
EXPIRES_MAX_S = 7 * 86400.0
HOLD_S = 300.0              # how long cards may stand idle for work that began meanwhile
HOLD_MAX_S = 1800.0
PAUSE_S = 600.0             # after a hold that led to nothing; doubles, an hour at most
PATIENCE_S = 600.0          # a service that is never seen idle is fenced after this long
QUIET_S = 3.0
LOOK_S = 5.0                # between looks at services
TYPICAL_S = 60.0            # a restart nobody has timed yet
STUCK_S = 90.0              # systemd took the order and this process still runs


class Refused(Exception):
    pass


def default_path() -> str:
    d = os.environ.get("LIVESTACK_LEDGER_DIR") or os.path.expanduser("~/.cache/livestack")
    return os.path.join(d, "restart-requests.json")


class Book:
    """The requests and the places of the callers sent away by a restart, in one JSON file."""

    def __init__(self, path: Optional[str] = None, clock: Callable[[], float] = time.time):
        self.path, self.clock, self.lock = path or default_path(), clock, threading.RLock()
        self.rows: Dict[str, dict] = {}
        self.places: dict = {}
        self.took_s: Optional[float] = None
        try:
            with open(self.path) as fh:
                doc = json.load(fh)
            self.rows = {r["id"]: r for r in doc["requests"]}
            self.places, self.took_s = doc.get("places") or {}, doc.get("took_s")
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as e:
            print(f"[yakgrid] {self.path} cannot be read, its restart requests are lost: {e}", flush=True)

    def save(self) -> None:
        with self.lock:
            ended = sorted((r for r in self.rows.values() if r["state"] not in OPEN), key=lambda r: r["ended"])
            for r in ended[:-KEEP]:
                del self.rows[r["id"]]
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = f"{self.path}.{os.getpid()}.tmp"
            with open(tmp, "w") as fh:
                json.dump({"requests": list(self.rows.values()), "places": self.places, "took_s": self.took_s}, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)

    def open(self) -> List[dict]:
        with self.lock:
            return [r for r in self.rows.values() if r["state"] in OPEN]

    def ask(self, scope: str, target: Optional[str], service: str, by: str, why: str,
            expires_s: float, hold_s: float, waits_for: List[dict], kinds: List[str] = ()) -> "tuple[dict, bool]":
        """(the request, whether it stood already). Asked twice it is one request, with the later expiry."""
        now = self.clock()
        with self.lock:
            for r in self.open():
                if r["scope"] == scope and r["target"] == target:
                    if by not in r["asked_by"]:
                        r["asked_by"].append(by)
                    r["expires"] = max(r["expires"], now + expires_s)
                    self.save()
                    return r, True
            r = {"id": "restart-" + uuid.uuid4().hex[:10], "scope": scope, "target": target, "service": service, "kinds": list(kinds),
                 "by": by, "asked_by": [by], "why": why, "asked": now, "expires": now + expires_s, "hold_s": hold_s,
                 "state": "waiting", "waits_for": waits_for, "round": 1, "round_began": now, "not_before": 0.0,
                 "tried": [], "drain_id": None, "held_since": None}
            self.rows[r["id"]] = r
            self.save()
            return r, False

    def end(self, r: dict, state: str, said: str) -> None:
        with self.lock:
            r.update(state=state, said=said, ended=self.clock())
            self.save()


class Keeper:
    """Carries the requests out. The host's `hostd` gives it what it needs to see and to do."""

    def __init__(self, book: Book, broker, drains, *, drain_state, busy_now, act, guard, node_busy, notify, tell=lambda: None):
        self.book, self.broker, self.drains = book, broker, drains
        self.drain_state, self.busy_now, self.act = drain_state, busy_now, act
        self.guard, self.node_busy, self.notify, self.tell = guard, node_busy, notify, tell
        self.quiet_since: Optional[float] = None
        self.deps = None
        self.looked: Dict[str, float] = {}      # request id -> when its services were last asked

    # -- what runs -----------------------------------------------------------
    def work(self) -> List[dict]:
        """The jobs that hold a card or a hosted slot of this broker now."""
        b, now, wall = self.broker, self.broker._now(), self.book.clock()
        rows = [{"id": x["lease_id"], "what": x["device_id"], "owner": x["owner"], "since": wall - (now - x["created_at"])}
                for x in b.exclusive_store.active()]
        shares = getattr(b, "reservations", None)
        for key, e in list(shares.shared.items()) if shares is not None else ():
            if e["expires_at"] > now:
                rows.append({"id": key, "what": f"part of {e['device']}", "owner": e["owner"], "since": None})
        for key, e in list(getattr(b, "hosted_leases", {}).items()):
            rows.append({"id": f"hosted:{key}", "what": key, "owner": e.get("owner") if isinstance(e, dict) else None, "since": None})
        return rows

    def left(self, r: dict) -> List[dict]:
        """Of the work this round waits for, what still runs. A service is struck off by `look`."""
        running = {w["id"] for w in self.work()}
        return [w for w in r["waits_for"] if w["id"] in running or w["id"].startswith("service:")]

    # -- the gate ------------------------------------------------------------
    def standing(self) -> Optional[dict]:
        return next((r for r in self.book.open() if r["scope"] == "broker"), None)

    def gate(self) -> Optional[dict]:
        """What a caller is told while no new work starts here, else None. Whoever is about to
        start work asks with `broker.entry` held and starts it before letting go."""
        r = self.standing()
        if r is None:
            return None
        with self.broker.entry:
            if r["state"] == "waiting":
                now = self.book.clock()
                if now >= r["expires"] or now < r["not_before"]:
                    return None
                if r["waits_for"] is None:      # the pause is over: a new round, for what runs now
                    r.update(waits_for=self.work(), round_began=now)
                    self.book.save()
                if self.left(r) or self.drains.open_matching("broker", None):
                    return None                 # or somebody restarts it by hand just now
                self._hold(r)
            return self.answer(r) if r["state"] in ("holding", "restarting") else None

    def _hold(self, r: dict) -> None:
        now = self.book.clock()
        d = self.drains.start("broker", None, [], f"{r['why']} ({r['id']})", r["hold_s"], r["by"], restart_id=r["id"])
        r.update(state="holding", drain_id=d["drain_id"], held_since=now, held_until=now + r["hold_s"])
        self.quiet_since = None
        self.book.save()
        print(f"[yakgrid] {r['id']}: the work it waited for has ended; no new work until the restart", flush=True)
        self.broker.set_hold(self.answer(r))
        self.tell()

    def answer(self, r: dict) -> dict:
        now, takes = self.book.clock(), self.book.took_s or TYPICAL_S
        most = max(0.0, r["held_until"] - now) + takes
        return {"granted": False, "draining": True, "held": True, "retry_after_s": 5, "drain_id": r["drain_id"],
                "restart_id": r["id"], "about_s": round(takes), "at_most_s": round(most),
                "reason": f"{self.broker.host_id}'s YakGrid broker restarts now that the work it waited for has ended "
                          f"({r['why']}; asked by {r['by']}). About {takes:.0f} s, {most:.0f} s at most, and a place in "
                          f"line is kept: ask again"}

    def news(self) -> dict:
        """For a leaseholder's heartbeat. Nobody is stopped."""
        r = self.standing()
        if r is None or r["state"] not in ("waiting", "holding"):
            return {}
        return {"restart_wanted": {"id": r["id"], "why": r["why"], "by": r["by"], "since": r["asked"], "expires": r["expires"],
                                   "note": "for information: a job that can continue later may end at its next checkpoint"}}

    # -- the driver ----------------------------------------------------------
    def tick(self) -> None:
        for r in self.book.open():
            try:
                {"waiting": self._waiting, "holding": self._holding, "restarting": self._restarting,
                 "verifying": self._verifying}[r["state"]](r)
            except Exception as e:
                self._note(r, f"{type(e).__name__}: {e}"[:300])

    def _note(self, r: dict, text: Optional[str]) -> None:
        if r.get("seen") != text:
            r["seen"] = text
            self.book.save()

    def _finish(self, r: dict, state: str, said: str) -> None:
        self.book.end(r, state, said)
        print(f"[yakgrid] {r['id']} {state}: {said}", flush=True)
        self.notify("drain-ended", {**r, "drain_id": r["id"], "reason": r["why"]}, r["asked_by"])

    def _waiting(self, r: dict) -> None:
        now = self.book.clock()
        if now >= r["expires"]:
            with self.broker.entry:
                if r["state"] != "waiting":
                    return
                names = "; ".join(describe(w) for w in self.left({**r, "waits_for": r["waits_for"] or self.work()}))
                return self._finish(r, "expired", "not restarted. " + (
                    f"Still running: {names}" if names else (r["tried"] or ["no moment came"])[-1]))
        if now < r["not_before"]:
            return
        if r["scope"] == "node":
            return self._waiting_node(r, now)
        if any(w["id"].startswith("service:") for w in r["waits_for"] or ()) and now - self.looked.get(r["id"], 0) >= LOOK_S:
            self.looked[r["id"]] = now
            self.look(r, now)
        self.gate()

    def look(self, r: dict, now: float) -> None:
        """Strike off the services seen idle, or all of them once patience is out: they are fenced
        then, and what they are doing still ends by itself."""
        try:
            busy = self.guard.dependent_work(self.url, self.service)
        except Exception as e:
            self._note(r, f"cannot read the linked services: {e}"[:300])
            busy = None
        with self.broker.entry:
            if r["state"] != "waiting" or r["waits_for"] is None:
                return
            if busy is not None:
                self._note(r, "; ".join(busy) or None)
            if busy == [] or now - r["round_began"] >= PATIENCE_S:
                r["waits_for"] = [w for w in r["waits_for"] if not w["id"].startswith("service:")]
                self.book.save()

    def _waiting_node(self, r: dict, now: float) -> None:
        if now - self.looked.get(r["id"], 0) < LOOK_S:
            return
        self.looked[r["id"]] = now
        busy = self.node_busy(r)
        self._note(r, "; ".join(busy) or None)
        if busy and now - r["round_began"] < PATIENCE_S:
            return
        d = self.drains.open_matching("node", r["target"])
        if d is not None:       # somebody else's: let it end
            return self._note(r, f"drain {d['drain_id']} is open for it")
        d = self.drains.start("node", r["target"], r["kinds"], f"{r['why']} ({r['id']})", r["hold_s"], r["by"],
                              action="restart", service=r["service"], ready_timeout_s=240.0, restart_id=r["id"])
        r.update(state="holding", drain_id=d["drain_id"], held_since=now, held_until=now + r["hold_s"])
        self.book.save()

    def _holding(self, r: dict) -> None:
        d = self.drains.records.get(r["drain_id"]) or {"state": "interrupted", "why": "its drain is gone"}
        if r["scope"] == "node":
            if d["state"] == "done":
                return self._finish(r, "done", f"{r['service']} was restarted and answers")
            if d["state"] == "failed":
                return self._finish(r, "failed", d.get("why") or "the restart failed")
            if d["state"] == "interrupted":
                return self._finish(r, "failed", f"{d.get('why')}. Look whether {r['service']} was restarted before asking again")
            if d["state"] in ("timeout", "cancelled"):
                self._again(r, "; ".join(d.get("blocked_by") or []) or f"its drain was {d['state']}")
            return
        d = self.drain_state(d) if "drain_id" in d else d
        if d["state"] not in ("fencing", "drained"):
            return self._again(r, "; ".join(d.get("blocked_by") or []) or f"its drain was {d['state']}")
        why = [describe(w) for w in self.work()]
        if d["state"] == "fencing":
            why += self.busy_now()
        if not why:
            why = self._guarded(r)
        self._note(r, "; ".join(why) or None)
        if not why:
            return self._restart(r)
        if self.book.clock() >= r["held_until"]:
            self._again(r, "; ".join(why))
        else:
            self.broker.set_hold(self.answer(r))

    def _close_linked(self, r: dict, deps: dict) -> None:
        """No new callers for the services that stop with the broker, resident model or not. On
        zz-dragon (2026-12-31) they kept coming, and the restart had to hit a gap between two.
        By port: a facade knows itself by its mesh address, the guard finds it on loopback."""
        ports = sorted({p for _, url in deps.values() if url.startswith("http") and (p := urlsplit(url).port)})
        if ports != ((self.drains.records.get(r["drain_id"]) or {}).get("ports") or []):
            self.drains.update(r["drain_id"], ports=ports)

    def _guarded(self, r: dict) -> List[str]:
        """What still speaks against the restart, by the guard `safe_restart.py` uses: the linked
        services are known, theirs, and idle for a while. What cannot be read speaks against it."""
        try:
            deps = self.guard._dependencies(self.url, self.service)
            self._close_linked(r, deps)
            busy = self.guard._dependent_activity(deps, self.url)
        except Exception as e:
            self.quiet_since = None
            return [f"cannot verify the linked services: {e}"[:300]]
        now = time.monotonic()
        if busy or self.quiet_since is None or deps != self.deps:
            self.quiet_since, self.deps = (None if busy else now), deps
            return busy or ["linked services idle, looking once more"]
        return [] if now - self.quiet_since >= QUIET_S else ["linked services idle, looking once more"]

    def _again(self, r: dict, why: str) -> None:
        """Lift the hold and try a later round: cards must not stand idle for hours."""
        with self.broker.entry:
            now = self.book.clock()
            if r["drain_id"] and (self.drains.records.get(r["drain_id"]) or {}).get("state") in ("fencing", "drained"):
                self.drains.update(r["drain_id"], state="timeout", blocked_by=[why])
            pause = min(3600.0, PAUSE_S * 2 ** (r["round"] - 1))
            r["tried"] = [*r["tried"], f"round {r['round']}: held {now - r['held_since']:.0f} s, then lifted for: {why}"][-5:]
            r.update(state="waiting", round=r["round"] + 1, round_began=now + pause, not_before=now + pause,
                     waits_for=None, drain_id=None, held_since=None)
            self.book.save()
            self.broker.set_hold(None)
        print(f"[yakgrid] {r['id']}: {r['tried'][-1]}; again in {pause:.0f} s", flush=True)
        self.tell()

    def _restart(self, r: dict) -> None:
        with self.broker.entry:
            if r["state"] != "holding" or self.work():
                return
            if (self.drains.records.get(r["drain_id"]) or {}).get("state") not in ("fencing", "drained"):
                return
            r.update(state="restarting", acted=self.book.clock(), linked=sorted(self.guard.must_return(self.deps or {})))
            self.broker.set_hold({**self.answer(r), "leaving": True})
            self.book.save()
        # That answers whoever waits in this process. uvicorn waits for every open request when it
        # is stopped, and systemd would kill it only after its stop timeout.
        self.tell()
        end = time.monotonic() + 5
        while self.busy_now(everyone=True) and time.monotonic() < end:
            time.sleep(.05)
        with self.book.lock:
            self.book.places = self.broker.places_kept()
            self.book.save()
        why = self.act(r)
        if why:
            self._stay(r, why)

    def _restarting(self, r: dict) -> None:
        if self.book.clock() - r["acted"] >= STUCK_S:
            self._stay(r, f"systemd took the order {STUCK_S:.0f} s ago and this broker still runs")

    def _stay(self, r: dict, why: str) -> None:
        with self.broker.entry:
            self.drains.update(r["drain_id"], state="failed", why=why)
            self.broker.set_hold(None)
            self._finish(r, "failed", why)
        self.tell()

    # -- the next process ----------------------------------------------------
    def recover(self) -> None:
        """At broker start. A request to restart the broker is met by any start of it."""
        now = self.book.clock()
        for r in self.book.open():
            if r["scope"] == "broker":
                if r["state"] == "restarting":
                    r.update(state="verifying", verify_until=now + 240.0)
                else:
                    self._finish(r, "done", "the broker was started anew for another reason (a crash, a reboot or a person)")
            elif r["state"] == "holding" and (self.drains.records.get(r["drain_id"]) or {}).get("state") == "interrupted":
                pass            # `_holding` reads it
            elif r["waits_for"] is None and r["state"] == "waiting":
                r["round_began"] = r["not_before"]
        if self.book.places:
            self.broker.keep_places(self.book.places)
            self.book.places = {}
        self.book.save()

    def _verifying(self, r: dict) -> None:
        now = self.book.clock()
        try:
            deps = self.guard._dependencies(self.url, self.service)
            missing = sorted(set(r.get("linked") or []) - set(deps))
            if missing:
                raise RuntimeError(f"{', '.join(missing)} not back")
            self.guard._dependent_activity(deps, self.url)      # new work is allowed, silence is not
        except Exception as e:
            self._note(r, str(e)[:300])
            if now >= r["verify_until"]:
                self._finish(r, "failed", f"the broker restarted, but a linked service does not answer: {e}"[:400])
            return
        self.book.took_s = round(now - r["acted"], 1)
        self._finish(r, "done", f"restarted in {self.book.took_s:.0f} s; runs from {os.path.dirname(os.path.dirname(os.path.abspath(__file__)))}")

    # -- asking --------------------------------------------------------------
    url: str = ""
    service: str = ""

    def ask(self, *, by: str, why: str, target: Optional[str], service: str, kinds: List[str], expires_s: float, hold_s: float) -> dict:
        if target is None:
            waits = self.work()
            try:
                busy = self.guard.dependent_work(self.url, self.service)
            except Exception as e:
                # It may be readable later. Said at once, because until then nothing will happen.
                busy = [f"cannot read the linked services: {e}"[:300]]
            waits += [{"id": f"service:{n}", "what": text, "owner": None, "since": None} for n, text in enumerate(busy)]
        else:
            waits = [{"id": "service:0", "what": service, "owner": None, "since": None}]
        r, stood = self.book.ask("node" if target else "broker", target, service, by, why, expires_s, hold_s, waits, kinds)
        if not stood:
            print(f"[yakgrid] {r['id']} asked by {by} ({why}): {service} once its work is done", flush=True)
        return {**self.view_one(r), "already": stood}

    def cancel(self, rid: str, by: str, take_over: bool = False) -> dict:
        with self.broker.entry:
            r = self.book.rows.get(rid)
            if r is None:
                raise KeyError(rid)
            if r["state"] not in OPEN:
                return self.view_one(r)
            if r["state"] in ("restarting", "verifying") or (
                    r["scope"] == "node" and (self.drains.records.get(r["drain_id"]) or {}).get("state") in ("acting", "verifying")):
                raise Refused("the restart is being carried out")
            if by not in r["asked_by"] and not take_over:
                raise Refused(f"asked by {', '.join(r['asked_by'])}; say take_over to cancel it for them")
            if r["drain_id"]:
                self.drains.update(r["drain_id"], state="cancelled")
            if r["scope"] == "broker":
                self.broker.set_hold(None)
            self._finish(r, "cancelled", f"by {by}")
        self.tell()
        return self.view_one(r)

    def view_one(self, r: dict) -> dict:
        out = {**r, "host": self.broker.host_id}
        if r["state"] == "waiting" and r["scope"] == "broker":
            left = self.left(r) if r["waits_for"] is not None else self.work()
            services = [w for w in left if w["id"].startswith("service:")]
            if services and r.get("seen"):      # what they do now, not when it was asked
                left = [w for w in left if w not in services] + [{**services[0], "what": r["seen"]}]
            out["still"] = left
        return {**out, "says": says(out, self.book.clock())}

    def view(self) -> List[dict]:
        return [self.view_one(r) for r in sorted(list(self.book.rows.values()), key=lambda r: r["asked"])]


def describe(w: dict) -> str:
    if not w.get("owner"):
        return w["what"]
    since = w.get("since")
    return f"{w['owner']} on {w['what']}" + (time.strftime(" since %H:%M UTC", time.gmtime(since)) if since else "")


def says(r: dict, now: float) -> str:
    """One line for a person."""
    what = "the broker" if r["scope"] == "broker" else r["service"]
    head = f"restart of {what} on {r['host']} when its work is done ({r['why']}; {', '.join(r['asked_by'])})"
    if r["state"] == "waiting":
        if now < r["not_before"]:
            tail = f"next try in {max(0, r['not_before'] - now) / 60:.0f} min. {r['tried'][-1]}"
        else:
            still = "; ".join(describe(w) for w in r.get("still") or []) or r.get("seen")
            tail = f"waits for {still}" if still else "its moment has come, it begins within seconds"
        return f"{head}: {tail}. Lapses {time.strftime('%d %b %H:%M UTC', time.gmtime(r['expires']))}"
    if r["state"] == "holding":
        return f"{head}: no new work starts, {max(0, r['held_until'] - now):.0f} s at most" + (f"; {r['seen']}" if r.get("seen") else "")
    return f"{head}: {r['state']}" + (f", {r['said']}" if r.get("said") else "")


def load_guard():
    """`safe_restart.py` as a module: one guard, whoever restarts."""
    import importlib.util
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "examples", "yakgrid-llm", "safe_restart.py")
    spec = importlib.util.spec_from_file_location("livestack_safe_restart", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main(argv=None) -> int:
    import argparse
    import sys
    import urllib.error
    import urllib.request
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("action", choices=["ask", "list", "cancel", "wanted"], help="wanted: exit 0 when this broker waits to restart "
                   "(for a job to ask at its checkpoints), 1 when not")
    p.add_argument("id", nargs="?")
    p.add_argument("--by", default=os.environ.get("LIVESTACK_CLAIM_OWNER"))
    p.add_argument("--why")
    p.add_argument("--service", help="a service of that host by its systemd name or its node URL; default: the broker itself")
    p.add_argument("--expires-hours", type=float, default=EXPIRES_S / 3600)
    p.add_argument("--hold-minutes", type=float, default=HOLD_S / 60, help="how long new work may be held back for what began meanwhile")
    p.add_argument("--take-over", action="store_true", help="cancel what somebody else asked for")
    p.add_argument("--all", action="store_true", help="list the ended ones too")
    p.add_argument("--broker", default=os.environ.get("YAKGRID_BROKER_URL") or "http://127.0.0.1:8799")
    a = p.parse_args(argv)
    url, body, method = a.broker.rstrip("/") + "/yakgrid/restarts", None, "GET"
    if a.action == "ask":
        if not a.by or not a.why:
            p.error("ask needs --by and --why")
        body, method = {"by": a.by, "why": a.why, "service": a.service, "expires_s": a.expires_hours * 3600,
                        "hold_s": a.hold_minutes * 60}, "POST"
    elif a.action == "cancel":
        if not a.id or not a.by:
            p.error("cancel needs an id, as `list` prints it, and --by")
        url, body, method = f"{url}/{a.id}/cancel", {"by": a.by, "take_over": a.take_over}, "POST"
    request = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), method=method,
                                     headers={"content-type": "application/json"})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=60) as r:
            doc = json.load(r)
    except urllib.error.HTTPError as e:
        text = e.read(4096).decode(errors="replace")
        if e.code == 404 and a.action != "cancel":
            text = "this broker's release does not know standing requests; use safe_restart.py"
        print(f"refused: {text}", file=sys.stderr)
        return 2
    except OSError as e:
        print(f"the broker did not answer: {e}", file=sys.stderr)
        return 2
    if a.action == "wanted":
        rows = [r for r in doc["restarts"] if r["scope"] == "broker" and r["state"] in ("waiting", "holding")]
        for r in rows:
            print(r["says"])
        return 0 if rows else 1
    if a.action == "list":
        rows = [r for r in doc["restarts"] if a.all or r["state"] in OPEN]
        for r in rows:
            print(f"{r['id']}  {r['says']}")
        if not rows:
            print("no restart is asked for")
        return 0
    print(("asked for already: " if doc.get("already") else "") + f"{doc['id']}  {doc['says']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
