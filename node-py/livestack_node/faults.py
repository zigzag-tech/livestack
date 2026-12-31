"""Which parts of the fleet are broken, decided in one place.

A part is `device:<id>`, `service:<host>/<name>` or `host:<id>`. Detectors report evidence with
`observe`; only `FaultBook` turns evidence into a state, and everything that places work asks `out`.
See openspec `handle-faulty-parts` for the rules and why they are what they are.

    python -m livestack_node.faults list
    python -m livestack_node.faults retire device:zz-dragon/1a2b3c4d --by me --why "given up on"
    python -m livestack_node.faults recheck [<part>]       # measure again now; for whatever has just been repaired
    python -m livestack_node.faults repair|reboot|return|prove|work|report <part> ...

Fencing changes where NEW work goes. Nothing here kills, resets, reboots, deletes or reruns.
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Callable, Dict, List, NamedTuple, Optional

HEALTHY, SUSPECT, FENCED, PROVING = "healthy", "suspect", "fenced", "proving"
RETIRED, REPAIR, REBOOT = "retired", "repair", "reboot"
ACTIONS = {"retire": RETIRED, "repair": REPAIR, "reboot": REBOOT, "return": None}
STRIKES = 3
DAY_S = 86400.0
FLAPS = 4                       # this many fences in a day wait for a person
SCOPES = ("device", "host", "service")
UNKNOWN = "unknown"             # out, on evidence nobody has read again within its lifetime
RETURNED_S = 15.0               # the watch after a person returned a part
LINK_LIVES_S = 90.0


class Rule(NamedTuple):
    """How a kind of fault ends. ``steady_s``: good readings for this long clear it, doubling when it
    comes back within a day. ``direct``: an exact measurement with a return mark of its own, which one
    more reading confirms and nothing holds back. ``lives_s``: older evidence is `unknown`."""
    back: str
    steady_s: float = 60.0
    direct: bool = False
    lives_s: float = 60.0
    person: bool = False
    proof: bool = True              # a card also owes one small known-answer product


RULES = {
    "disk": Rule("more free space", 3.0, direct=True),
    "disk-write": Rule("a write that succeeds", 15.0),
    "memory": Rule("available memory, and programs that no longer wait for it", 30.0),
    "driver-hung": Rule("a driver that answers"),
    "driver-failed": Rule("a driver that answers"),
    "driver-replaced": Rule("the new driver loaded, usually by a reboot", 5.0, direct=True),
    "not-read": Rule("one reading of it", 3.0, direct=True, proof=False),
    "unreachable": Rule("an answer from it", 30.0, lives_s=LINK_LIVES_S),
    "broker-down": Rule("an answer from its broker", 10.0, lives_s=LINK_LIVES_S),
    "broker-hung": Rule("an answer from its broker", 30.0, lives_s=LINK_LIVES_S),
    "jobs-fail-here": Rule("a restart of that service, or time to try it again", 5.0),
    **{k: Rule("a person: prove it, then return it", person=True) for k in
       ("card-gone", "reset-required", "xid", "wrong-result", "proof-failed")},
}
REBOOT_S = 900.0                # a reboot that names no return time
KEEP = 20
LOADS_ONLY = ("disk", "disk-write", "memory", "driver-replaced")  # what is loaded still serves; nothing new is loaded or started
WINDOW_S = 48 * 3600.0          # work before a hard fault that its owner may want to recheck
PROOF_VALID_S = DAY_S


def scope(part: str) -> str:
    return part.split(":", 1)[0]


def valid_part(part) -> bool:
    return (isinstance(part, str) and len(part) <= 240 and scope(part) in SCOPES
            and len(part.split(":", 1)[1:]) == 1 and bool(part.split(":", 1)[1].strip()))


def state_is(rec: dict, *states: str) -> bool:
    return rec["state"] in states


def stamp(at: Optional[float]) -> str:
    return "?" if at is None else time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(at))


def rule(kind: Optional[str]) -> Rule:
    return RULES.get(kind or "", Rule("good readings"))


def ago(at: Optional[float]) -> str:
    if at is None:
        return ""
    s = time.time() - at
    return f"{s:.0f} s ago" if s >= 0 else f"in {-s:.0f} s"


class Refused(ValueError):
    """A person's action that cannot be taken; the text says why."""


class FaultBook:
    """The records of one broker. ``fenced_elsewhere(scope)`` and ``fleet_size(scope)`` are what the
    other brokers publish; ``boot_id`` is this machine's boot, which ends a planned reboot of it."""

    def __init__(self, path: Optional[str] = None, *, clock: Callable[[], float] = time.time,
                 log: Callable[[str], None] = lambda *_: None, notify: Optional[Callable[[dict], None]] = None,
                 host: str = "", boot_id: str = ""):
        self.path, self.clock, self.log, self.notify = path, clock, log, notify
        self.host = host
        self.boot_ids: Dict[str, str] = {host: boot_id} if boot_id else {}
        self.fenced_elsewhere: Callable[[str], int] = lambda _scope: 0
        self.fleet_size: Callable[[str], int] = lambda _scope: 0
        # What the watch knows: does a detector here read this part, and when does it look next?
        self.reads: Callable[[str], bool] = lambda _part: False
        self.next_read: Callable[[str], Optional[float]] = lambda _part: None
        self.changed: Callable[[str], None] = lambda _part: None        # called with the lock held: be quick
        self.recheck: Callable[[str, float], List[dict]] = lambda _part, _since: []
        self.lock = threading.RLock()
        self.parts: Dict[str, dict] = {}
        self.cards: Dict[str, dict] = {}        # device -> {uuid, pci}: a dead card cannot say who it is
        self.xid_at = 0.0                       # the newest kernel message already judged
        self._load()

    # -- the file -----------------------------------------------------------
    def _load(self) -> None:
        if not self.path or not os.path.exists(self.path):
            return
        try:
            with open(self.path) as fh:
                doc = json.load(fh)
            self.parts, self.cards = dict(doc["parts"]), dict(doc.get("cards") or {})
            self.xid_at = float(doc.get("xid_at") or 0.0)
        except (OSError, ValueError, KeyError, TypeError) as e:
            # Keep the unread file: it is the only record of what a person retired.
            self.log(f"[faults] {self.path} is unreadable ({type(e).__name__}: {e}); starting empty, file kept as .bad")
            try:
                os.replace(self.path, self.path + ".bad")
            except OSError:
                pass

    def save(self) -> None:
        if not self.path:
            return
        with self.lock:
            text = json.dumps({"parts": self.parts, "cards": self.cards, "xid_at": self.xid_at}, sort_keys=True)
            try:
                with open(self.path + ".tmp", "w") as fh:
                    fh.write(text)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(self.path + ".tmp", self.path)
            except OSError as e:                # a full disk is itself a fault we must still act on
                self.log(f"[faults] could not save {self.path}: {e}; the state is held in memory")

    # -- evidence -----------------------------------------------------------
    def _rec(self, part: str) -> dict:
        if not valid_part(part):
            raise Refused("a part is device:<id>, service:<host>/<name> or host:<id>")
        return self.parts.setdefault(part, {
            "state": HEALTHY, "since": self.clock(), "set_by": None, "kind": None, "reason": None, "hard": False,
            "evidence": {}, "kinds": [], "read_at": None, "fences": [], "repeats": [], "held_back": None, "person": None, "proof": None, "ok_since": None,
            "history": [], "recheck": []})

    def observe(self, part: str, detector: str, ok: Optional[bool], kind: str = "", detail: str = "", *,
                sure: bool = False, hard: bool = False, confirm_s: float = 20.0, hold: Optional[str] = None,
                needs: str = "") -> str:
        """One reading. ``ok=None``: could not tell, which neither accuses nor clears. ``hold``: why
        this must be seen and not acted on (the part is the last that can do its work). ``needs``: what
        exactly is missing."""
        with self.lock:
            now = self.clock()
            if ok is not False and part not in self.parts:
                return HEALTHY                  # nothing to record about a part that is well
            rec = self._rec(part)
            seen = rec["evidence"].get(detector)
            if ok is not None and detector != "freshness":
                rec["read_at"] = now
            if ok is None:
                if seen is not None:
                    seen["unknown"] = detail[:240]
            elif ok:
                rec["evidence"].pop(detector, None)
            else:
                if seen is None:
                    seen = rec["evidence"][detector] = {"since": now, "n": 0, "sure": False, "hard": False}
                seen.pop("unknown", None)
                seen.update(at=now, n=seen["n"] + 1, kind=kind, detail=detail[:240], confirm_s=confirm_s, needs=needs[:240],
                            sure=seen["sure"] or sure, hard=seen["hard"] or hard, hold=hold)
            self._settle(part, rec, now)
            return self.state(part)

    def tick(self) -> None:
        """Let time pass: proving ends, a planned reboot runs out."""
        with self.lock:
            now = self.clock()
            for part, rec in list(self.parts.items()):
                self._settle(part, rec, now)

    def _planned(self, rec: dict, now: float) -> Optional[str]:
        """`retired`, `repair` or `reboot` while that stands, else None."""
        person = rec["person"] or {}
        state = ACTIONS.get(person.get("action"))
        if state == REBOOT and person.get("until", 0) <= now:
            return None
        return state

    def _settle(self, part: str, rec: dict, now: float) -> None:
        if self._planned(rec, now):
            # A planned absence is not a fault. What is seen meanwhile still counts at the return.
            for name, e in rec["evidence"].items():
                if e["hard"] and not e.get("counted") and (e["sure"] or e["n"] >= STRIKES and now - e["since"] >= e["confirm_s"]):
                    e["counted"] = rec["hard"] = True
                    if name != "proof":
                        rec["proof"] = None
                    self.save()
            return
        bad = list(rec["evidence"].values())
        due = [e for e in bad if e["sure"] or (e["n"] >= STRIKES and now - e["since"] >= e["confirm_s"])]
        ripe = [e for e in due if not e.get("hold")]
        if due and not ripe and state_is(rec, HEALTHY, SUSPECT) and rec["held_back"] != due[0]["hold"]:
            rec["held_back"] = due[0]["hold"]
            self._move(part, rec, SUSPECT, f"{due[0]['kind']}: {due[0]['detail']}", now, due[0]["kind"], force=True)
        for name in ("fences", "repeats"):
            rec[name] = [t for t in rec[name] if now - t < DAY_S]
        state = rec["state"]
        if ripe and state in (FENCED, PROVING):
            rec["kinds"] = sorted({*rec["kinds"], *(e["kind"] for e in ripe)})
        if ripe and state != FENCED:
            worst = next((e for e in ripe if e["hard"]), ripe[0])
            # One being watched is out already: the limit is on taking more out, not on keeping it.
            over = None if state == PROVING else self._over_limit(part)
            if over:
                if rec["held_back"] != over:
                    rec["held_back"] = over
                    self._move(part, rec, SUSPECT, f"{worst['kind']}: {worst['detail']}", now, worst["kind"], force=True)
                return
            rec["held_back"] = None
            rec["fences"].append(now)
            rec["kinds"] = sorted({*(rec["kinds"] if state == PROVING else ()), *(e["kind"] for e in ripe)})
            if not all(rule(e["kind"]).direct for e in ripe):
                rec["repeats"].append(now)
            rec["hard"] = rec["hard"] or any(e["hard"] for e in ripe)
            rec["flapping"] = rec.get("flapping") or len(rec["repeats"]) >= FLAPS
            rec["proof"] = None
            if rec["hard"]:                     # reading the ledger takes a while; placement does not wait for it
                threading.Thread(target=self._list_work, args=(part, rec, now - WINDOW_S), daemon=True).start()
            self._move(part, rec, FENCED, f"{worst['kind']}: {worst['detail']}", now, worst["kind"])
        elif state == FENCED:
            if ripe and any(e["hard"] for e in ripe) and not rec["hard"]:
                worst = next(e for e in ripe if e["hard"])
                rec["hard"] = True
                self._move(part, rec, FENCED, f"{worst['kind']}: {worst['detail']}", now, worst["kind"], force=True)
            if not bad and not self.needs_person(rec):
                rec["ok_since"] = now
                self._move(part, rec, PROVING, rec["reason"], now, rec["kind"])
        elif bad and state == HEALTHY:
            self._move(part, rec, SUSPECT, f"{bad[0]['kind']}: {bad[0]['detail']}", now, bad[0]["kind"])
        elif bad and state == PROVING:
            rec["ok_since"] = now               # not steady: the watch starts again
        elif not bad and state == SUSPECT:
            rec["held_back"] = None
            self._move(part, rec, HEALTHY, "the evidence went away", now, None)
        elif not bad and state == PROVING and now - (rec["ok_since"] or now) >= self.prove_s(part, rec):
            if self.reads(part) and (rec["read_at"] or 0) <= rec["ok_since"]:
                return                          # time alone clears nothing: it has to be read again
            if self.needs_proof(part, rec):
                return                          # steady, but nothing has been computed on it yet
            rec.update(hard=False, kinds=[])
            self._move(part, rec, HEALTHY, "steady for its proving time", now, None)

    def _list_work(self, part: str, rec: dict, since: float) -> None:
        try:
            work = self.recheck(part, since)[:200]
        except Exception as e:
            self.log(f"[faults] could not list the work done on {part}: {type(e).__name__}: {e}")
            return
        with self.lock:
            rec["recheck"] = work
            self.save()

    def needs_proof(self, part: str, rec: Optional[dict] = None) -> bool:
        """A card that came back by itself still owes one small known-answer computation."""
        rec = rec or self.parts.get(part) or {}
        if scope(part) != "device" or rec.get("state") != PROVING:
            return False
        if (rec.get("person") or {}).get("action") == "return" and not rec["fences"]:
            return False                        # a person answered for it
        if rec["kinds"] and not any(rule(k).proof for k in rec["kinds"]):
            return False
        return not (rec.get("proof") or {}).get("ok")

    def needs_person(self, rec: dict) -> bool:
        return bool(rec["hard"] or rec.get("flapping"))

    @staticmethod
    def prove_s(part: str, rec: dict) -> float:
        again = 2 ** max(0, min(len(rec["repeats"]), FLAPS) - 1)
        return max((rule(k).steady_s * (1 if rule(k).direct else again) for k in rec["kinds"]), default=RETURNED_S)

    def stale(self, part: str) -> bool:
        """Is ``part`` out on evidence that nobody has read again within its lifetime?"""
        rec, now = self.parts.get(part), self.clock()
        if rec is None or rec["state"] not in (FENCED, PROVING) or self.needs_person(rec) or self._planned(rec, now):
            return False
        if rec["evidence"]:
            return any(now - e["at"] > rule(e["kind"]).lives_s for e in rec["evidence"].values())
        return self.reads(part) and now - max(rec["read_at"] or 0, rec["ok_since"] or 0) > max((rule(k).lives_s for k in rec["kinds"]), default=60.0)

    def _over_limit(self, part: str) -> Optional[str]:
        kind = scope(part)
        mine = sum(1 for p, r in self.parts.items() if p != part and scope(p) == kind and r["state"] in (FENCED, PROVING)
                   and not self._planned(r, self.clock()))
        total = max(self.fleet_size(kind), 0)
        allowed = max(2, total // 3)
        already = mine + self.fenced_elsewhere(kind)
        if already < allowed:
            return None
        return (f"{already} {kind} parts are already fenced automatically, the limit is {allowed}; "
                "a person must look before more are taken out")

    def _move(self, part, rec, state, reason, now, kind, *, by: Optional[str] = None, force: bool = False) -> None:
        if rec["state"] == state and not force:
            return
        rec.update(state=state, since=now, reason=reason, kind=kind, set_by=by or "detector")
        rec["history"] = (rec["history"] + [{"at": now, "state": self.state(part), "by": rec["set_by"], "reason": reason}])[-KEEP:]
        self.log(f"[faults] {part} {self.state(part)} ({rec['set_by']}): {reason}"
                 + (f" -- HELD BACK: {rec['held_back']}" if rec["held_back"] else ""))
        self.save()
        self.changed(part)
        if self.notify and (state == FENCED or rec["held_back"] or state == HEALTHY and by is None and kind is None
                            and any(h["state"] == FENCED for h in rec["history"][-4:-1])):
            try:
                self.notify({"event": "held_back" if rec["held_back"] else state, **self.view_one(part)})
            except Exception as e:
                self.log(f"[faults] notify failed: {type(e).__name__}: {e}")

    # -- what a person says -------------------------------------------------
    def act(self, part: str, action: str, by: str, why: str, *, until: Optional[float] = None,
            take_over: bool = False, without_proof: bool = False) -> dict:
        if action not in ACTIONS:
            raise Refused(f"action is one of {', '.join(ACTIONS)}")
        if not isinstance(by, str) or not by.strip() or not isinstance(why, str) or not why.strip():
            raise Refused("'by' and 'why' are required: the record is what the next person reads")
        with self.lock:
            now = self.clock()
            fresh = part not in self.parts
            rec = self._rec(part)
            held = rec["person"] or {}
            if (held.get("action") in ("repair", "reboot") and self._planned(rec, now) and held["by"] != by and not take_over):
                raise Refused(f"{held['by']} has had {part} for {held['action']} since {stamp(held['at'])}: {held['why']}. "
                              "Talk to them, or say take_over")
            if action == "reboot":
                if scope(part) != "host":
                    raise Refused("only a host reboots")
                until = until if until is not None else now + REBOOT_S
                if not now < until <= now + DAY_S:
                    raise Refused("a reboot returns within 24 hours")
            if action == "return":
                proof = rec["proof"] or {}
                proved = proof.get("ok") and proof.get("long") and now - proof["at"] < PROOF_VALID_S
                if rec["hard"] and not proved and not without_proof:
                    raise Refused(f"{part} had a hard fault ({rec['reason']}) and no sustained proof has passed since. "
                                  "Run `prove` first, or say without_proof")
                if fresh:
                    del self.parts[part]
                    raise Refused(f"{part} has no record here")
            self._adopt(part, rec, {"action": action, "by": by.strip()[:80], "why": why.strip()[:240], "at": now,
                                    **({"until": until} if until is not None else {}),
                                    **({"without_proof": True} if without_proof else {}),
                                    **({"boot_id": self.boot_ids.get(part.split(":", 1)[1])} if action == "reboot" else {})})
            return self.view_one(part)

    def note(self, part: str, by: str, why: str, at: Optional[float] = None) -> dict:
        """Write something into a part's history: a fault that was over before this record existed, a
        proof made by hand. It changes no state."""
        if not isinstance(by, str) or not by.strip() or not isinstance(why, str) or not why.strip():
            raise Refused("'by' and 'why' are required: the record is what the next person reads")
        with self.lock:
            now = self.clock()
            if at is not None and not 0 < at <= now:
                raise Refused("'at' is a past time")
            rec = self._rec(part)
            row = {"at": at or now, "state": "note", "by": by.strip()[:80], "reason": why.strip()[:240]}
            rec["history"] = sorted(rec["history"] + [row], key=lambda h: h["at"])[-KEEP:]
            self.log(f"[faults] {part} note ({row['by']}): {row['reason']}")
            self.save()
            return self.view_one(part)

    def _adopt(self, part: str, rec: dict, person: dict) -> None:
        rec["person"] = person
        if person["action"] == "return" and rec["fences"] and rec["fences"][-1] > person["at"]:
            return                              # it broke again after that word was given
        if person["action"] == "return":
            rec.update(hard=False, flapping=False, evidence={}, fences=[], repeats=[], kinds=[], held_back=None, ok_since=person["at"])
            self._move(part, rec, PROVING, person["why"], self.clock(), None, by=person["by"], force=True)
        else:
            self._move(part, rec, rec["state"], person["why"], self.clock(), rec["kind"], by=person["by"], force=True)

    def adopt(self, published: Dict[str, dict]) -> None:
        """Take over what people said at other brokers: the newest word on a part wins everywhere."""
        with self.lock:
            for part, row in (published or {}).items():
                person = (row or {}).get("person") if isinstance(row, dict) else None
                if (not valid_part(part) or not isinstance(person, dict) or person.get("action") not in ACTIONS
                        or not isinstance(person.get("at"), (int, float)) or person["at"] > self.clock() + 300):
                    continue
                have = (self.parts.get(part) or {}).get("person") or {}
                if person["at"] > have.get("at", 0):
                    self._adopt(part, self._rec(part), dict(person))

    def host_is_back(self, host: str, boot_id: Optional[str]) -> None:
        """``host`` answered; a planned reboot of it is over once its boot id is another one."""
        with self.lock:
            if boot_id:
                self.boot_ids[host] = boot_id
            rec = self.parts.get(f"host:{host}")
            person = (rec or {}).get("person") or {}
            if person.get("action") == "reboot" and boot_id and person.get("boot_id") not in (None, boot_id):
                rec["person"] = {**person, "action": "return", "at": self.clock(), "why": "back from: " + person["why"]}
                rec.update(evidence={}, kinds=[], ok_since=self.clock())
                self._move(f"host:{host}", rec, PROVING, "back from a planned reboot", self.clock(), None, by=person["by"], force=True)

    def note_proof(self, part: str, ok: Optional[bool], detail: str, *, by: str, long: bool) -> None:
        with self.lock:
            rec = self._rec(part)
            rec["proof"] = {"ok": ok, "detail": detail[:240], "at": self.clock(), "by": by, "long": long}
            self.log(f"[faults] proof of {part} by {by}: {'passed' if ok else 'could not run' if ok is None else 'FAILED'}: {detail}")
            if ok is False:
                self.observe(part, "proof", False, "wrong-result" if "wrong" in detail else "proof-failed", detail, sure=True, hard=True)
            self.save()

    # -- what everyone else reads --------------------------------------------
    def state(self, part: str) -> str:
        rec = self.parts.get(part)
        return HEALTHY if rec is None else self._planned(rec, self.clock()) or (UNKNOWN if self.stale(part) else rec["state"])

    def out(self, part: str) -> Optional[str]:
        """Why ``part`` takes no new work, or None."""
        with self.lock:
            rec = self.parts.get(part)
            if rec is None:
                return None
            state = self.state(part)
            if state in (HEALTHY, SUSPECT):
                return None
            person = rec["person"] or {}
            if state in (RETIRED, REPAIR, REBOOT):
                late = person.get("until") is not None and person["until"] <= self.clock()
                return (f"{state} by {person['by']} since {stamp(person['at'])}: {person['why']}"
                        + (f"; expected back {stamp(person['until'])}" if person.get("until") else "") + (" (overdue)" if late else ""))
            if state == UNKNOWN:
                return (f"unknown: last read {stamp(rec['read_at'])} ({rec['reason']}) and not since; being read again; "
                        + self.clears(part))
            return f"out of service since {stamp(rec['since'])}: {rec['reason']}; {self.clears(part)}"

    def loads_only(self, part: str) -> bool:
        """Out only for new loads and jobs: what is resident there may go on answering."""
        with self.lock:
            rec = self.parts.get(part)
            return (bool(rec) and rec["state"] in (FENCED, PROVING) and not self._planned(rec, self.clock())
                    and bool(rec["kinds"]) and set(rec["kinds"]) <= set(LOADS_ONLY))

    def comes_back(self, part: str) -> bool:
        """Could ``part`` take work again without a person doing something?"""
        rec = self.parts.get(part)
        return rec is None or self.state(part) not in (RETIRED, REPAIR) and not (rec["state"] == FENCED and self.needs_person(rec))

    def clears(self, part: str) -> str:
        rec = self.parts[part]
        state = self.state(part)
        if state == RETIRED:
            return "stays out until a person returns it"
        if state == REPAIR:
            return f"until {rec['person']['by']} returns it"
        if state == REBOOT:
            return "until it answers from a new boot"
        if rec["hard"]:
            return "waits for a person: prove it, then return it"
        if rec["state"] == FENCED and self.needs_person(rec):
            return f"waits for a person: it failed {FLAPS} times in a day"
        if rec["state"] in (FENCED, PROVING) and rec["evidence"]:
            missing = sorted({e.get("needs") or rule(e["kind"]).back for e in rec["evidence"].values()})
            return f"needs {' and '.join(missing)}; returns {self.prove_s(part, rec):.0f} s after that"
        if rec["state"] == FENCED:
            return f"returns after {self.prove_s(part, rec):.0f} s of good readings"
        if rec["state"] == PROVING:
            if rec["proof"] and rec["proof"]["ok"] is None and self.needs_proof(part, rec):
                return f"waits for a person: it cannot be proved here ({rec['proof']['detail']})"
            return f"being watched for {self.prove_s(part, rec):.0f} s"
        return ""

    def view_one(self, part: str) -> dict:
        rec = self.parts[part]
        return {"part": part, **rec, "state": self.state(part), "auto": self._planned(rec, self.clock()) is None and rec["state"] in (FENCED, PROVING),
                "clears": self.clears(part), "out": self.out(part), "next_read_at": self._next(part)}

    def _next(self, part: str) -> Optional[float]:
        """When it is looked at next; None where only a person's word or proof counts."""
        return self.next_read(part) if self.comes_back(part) else None

    def view(self) -> List[dict]:
        with self.lock:
            return [json.loads(json.dumps(self.view_one(p))) for p in sorted(self.parts)
                    if self.state(p) != HEALTHY or self.parts[p]["history"]]

    def published(self) -> Dict[str, dict]:
        """For the other brokers: what is out, and everything a person said."""
        with self.lock:
            return {p: {"state": self.state(p), "auto": self.view_one(p)["auto"], "out": self.out(p), "person": r["person"],
                        "since": r["since"], "read_at": r["read_at"], "next_read_at": self._next(p), "clears": self.clears(p)}
                    for p, r in self.parts.items() if r["person"] or self.state(p) != HEALTHY}


def default_path(host: str) -> str:
    root = os.environ.get("LIVESTACK_LEDGER_DIR") or os.path.expanduser("~/.cache/livestack")
    return os.path.join(root, f"faults-{host}.json")


def notify_command(doc: dict) -> None:
    """Hand an alert to `LIVESTACK_FAULT_NOTIFY_CMD` (one JSON document on stdin), detached."""
    command = os.environ.get("LIVESTACK_FAULT_NOTIFY_CMD")
    if not command:
        return
    import subprocess
    child = subprocess.Popen(command, shell=True, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    child.stdin.write(json.dumps(doc).encode())
    child.stdin.close()
    threading.Thread(target=child.wait, daemon=True).start()


def main() -> None:
    import argparse
    import sys
    import urllib.error
    import urllib.request
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("action", choices=["list", "recheck", "work", "prove", "report", "note", *ACTIONS])
    p.add_argument("part", nargs="?")
    p.add_argument("--by", default=os.environ.get("LIVESTACK_CLAIM_OWNER"))
    p.add_argument("--why")
    p.add_argument("--back-in-minutes", type=float, help="with repair or reboot: when it is expected back")
    p.add_argument("--at", type=float, help="with note: when it happened, in seconds since 1970")
    p.add_argument("--take-over", action="store_true", help="although somebody else has it for repair")
    p.add_argument("--without-proof", action="store_true", help="return a hard-faulted card nobody has proved")
    p.add_argument("--minutes", type=float, default=10, help="with prove: how long the card computes at full load")
    p.add_argument("--broker", default="http://127.0.0.1:8799", help="for a host that is down, any other broker")
    a = p.parse_args()
    if a.action not in ("list", "recheck") and not a.part:
        p.error("name a part, as `list` prints it")
    url, body = a.broker.rstrip("/") + "/yakgrid/faults", None
    if a.action == "work":
        import urllib.parse
        url += "/work?part=" + urllib.parse.quote(a.part, safe="")
    elif a.action == "recheck":
        url, body = url + "/recheck", {"part": a.part} if a.part else {}
    elif a.action != "list":
        body = {k: v for k, v in dict(action=a.action, part=a.part, by=a.by, why=a.why, take_over=a.take_over or None,
                without_proof=a.without_proof or None, at=a.at, minutes=a.minutes if a.action == "prove" else None,
                back_in_s=a.back_in_minutes and a.back_in_minutes * 60).items() if v is not None}
    request = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                                     headers={"content-type": "application/json"})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=60) as r:
            doc = json.load(r)
    except urllib.error.HTTPError as e:
        print(f"refused: {e.read(4096).decode(errors='replace')}", file=sys.stderr)
        raise SystemExit(1)
    except OSError as e:
        print(f"the broker did not answer: {e}", file=sys.stderr)
        raise SystemExit(1)
    if a.action in ("list", "recheck"):
        for row in doc["parts"]:
            past = row.get("history") or []
            said = row["out"] or (row["reason"] if row["state"] != HEALTHY or not past
                                  else f"in service; last: {stamp(past[-1]['at'])} {past[-1]['by']}: {past[-1]['reason']}")
            print(f"{row['state']:9} {row['part']}: {said}" + (f"  HELD BACK: {row['held_back']}" if row["held_back"] else ""))
            if row["state"] != HEALTHY:
                print(" " * 10 + f"last read {ago(row.get('read_at')) or 'never here'}, next {ago(row.get('next_read_at')) or 'by a person'}")
        for row in doc.get("restarts") or []:
            print(f"{'restart':9} {row['says']}")
        if not doc["parts"]:
            print("nothing is recorded as faulty here" if a.action == "list" else "measured again: nothing is out of service")
        return
    print(json.dumps(doc, indent=2))


if __name__ == "__main__":
    main()
