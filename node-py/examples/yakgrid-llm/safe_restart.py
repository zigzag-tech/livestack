#!/usr/bin/env python3
"""Restart yakgrid-llm only when nothing is in flight. The only sanctioned way to restart it.

2026-12-02: two restarts judged "idle" from the journal (no `POST /v1` lines in 90 s)
cut a live story run: a critic call on one node got a 503, and another node refused
connections for 100 s. An access-log line is written when a response STARTS, so a long
generation that began earlier is invisible to it, and a request this node forwarded to a
peer never appears in a local queue at all. The node itself knows; this asks it:

* `GET /livestack/capability` -> `load.in_flight` with `in_flight_source: "server"`: every
  request the facade is proxying, forwarded ones included (`_busy` in server.py);
* `GET /livestack/residence` -> each unit's `queue.in_flight` / `queue.waiting`;
* `GET /health` -> each unit's `loading` (a load someone is waiting on).
* `load.requests_open` and health `requests_open` count HTTP work before
  engine admission. Older local LLMs require an idle Linux TCP listener too.
* A resident model's host RAM shortfall must fit the host broker's unpromised
  balance before opening a fence and again before dispatch.

Busy is refused. Unreadable is refused too (never "probably idle"). Idle must hold for
`--quiet-s` of consecutive checks before the restart, which narrows (does not close) the
race with a request arriving in between. `--wait-s` waits, bounded, for idle.

`--broker URL` restarts the HOST BROKER (livestack-hostd) instead, through YakGrid's drain:
First establish the local services systemd will stop with this broker and wait for
those facades to be idle. Verify them again after draining and after restarting.
`POST /yakgrid/drain` fences new admissions (callers are told to ask again), the
admissions already waiting inside the broker finish, and only a `drained` broker is
restarted. A broker that predates the drain endpoint is waited on until
`GET /yakgrid/admissions` reads 0 in progress. A restart that dropped waiting admissions
cut a FLUX painting on 2026-12-02.

`--fence BROKER --node-url URL` also fences the node at its host broker while waiting (a
node drain, closed `done` after the restart, `cancelled` otherwise). It works for
process-node facades too: they report a unit `busy` instead of a queue.

`--broker-acts BROKER --node-url URL` hands the whole restart to the node's host broker (a
drain with action restart: fence, wait for the node's work, restart its service, verify) and
reports what it says. This is the default way to restart a process node now.

A card leased whole makes its facade answer 503 `device_busy`. That is read as busy (or, for the
restart of a single service, as no matter of its own) once the broker's lease list confirms it.
`--when-done WHY --by YOU` then leaves the restart with the broker (livestack_node/restarts.py).

Exit: 0 restarted (or idle, with --check), 3 busy, 2 unreadable or restart failed, 4 the broker
does it when the present work is done.
"""
import argparse
import json
import re
import shlex
import urllib.parse
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

MAX_WAIT_S = 3600.0


def _get(base: str, path: str, timeout: float) -> dict:
    with urllib.request.urlopen(base.rstrip("/") + path, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def local_clients(base: str) -> bool:
    """Legacy Linux LLMs only counted engine work and forwarding. Check
    the actual listener for clients waiting before either counter starts.
    This must run in the listener's network namespace. Long-lived idle
    connections may delay a handover, so report them explicitly."""
    url = urllib.parse.urlsplit(base)
    if url.hostname not in ("127.0.0.1", "::1") or not url.port:
        raise RuntimeError("legacy listener verification requires a local loopback address")
    listening = False
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        with open(path, encoding="ascii") as table:
            fields = table.readline().split()
            if fields[1:2] != ["local_address"] or fields[3:4] != ["st"]:
                raise RuntimeError("unreadable local TCP table")
            for number, line in enumerate(table, 1):
                if number > 65536:
                    raise RuntimeError("local TCP table exceeds scan limit")
                row = line.split()
                if int(row[1].rsplit(":", 1)[1], 16) != url.port:
                    continue
                if row[3] == "0A":  # LISTEN
                    listening = True
                elif row[3] not in {"04", "05", "06", "07", "09", "0B"}:
                    # SYN_RECV, ESTABLISHED, CLOSE_WAIT or unknown. A
                    # socket already closed by the server cannot serve.
                    return True
    if not listening:
        raise RuntimeError("legacy local listener not observed")
    return False


LEASED = "its card is leased whole"


def _device_busy(broker: str, capability: dict, body: dict, timeout: float) -> "str | None":
    """What a facade means by 503 `device_busy`, checked against the broker's own list: who leases
    its card, or None when its cards are out of service and it is well itself. Raises otherwise."""
    cards = {c for c in [capability.get("device_id"), *(capability.get("device_candidates") or [])] if c}
    seen = _get(broker, "/yakgrid/device-leases", timeout)
    owners = sorted({str(x["owner"]) for x in seen["device_leases"] if x["device_id"] in cards
                     and x["state"] in ("draining", "exclusive", "expired_draining")})
    if owners:
        return f"{LEASED} by {', '.join(owners)}"
    if cards and cards <= set(seen.get("out_of_service") or {}) and body.get("degraded") is False:
        return None
    raise RuntimeError("facade says its device is busy, and its broker knows neither a lease nor a fault")


def _health(base: str, timeout: float, broker, capability: dict) -> "tuple[dict, str | None]":
    """(/health, who leases the card). An error answer that is not understood raises."""
    for again in (True, False):
        try:
            return _get(base, "/health", timeout), None
        except urllib.error.HTTPError as e:
            if e.code != 503 or broker is None:
                raise
            body = json.loads(e.read())
            if not isinstance(body, dict) or body.get("status") != "device_busy":
                raise RuntimeError(f"facade health is not ok: {str(body)[:200]}") from e
            try:
                return {**body, "status": "ok"}, _device_busy(broker, capability, body, timeout)
            except RuntimeError:
                if not again:
                    raise
                time.sleep(3.5)         # the facade looks at the leases every 3 s; this one may just have ended


def activity(base: str, timeout: float = 5.0, *, strict: bool = False, broker=None, leases=None) -> "list[str]":
    """What is in flight on the node, as reasons; [] means idle. Raises if unreadable. With the
    ``broker`` that knows its card, a card leased to another job is one more reason, or goes into
    the list ``leases`` when that job is no matter of the restart."""
    busy = []
    capability = _get(base, "/livestack/capability", timeout)
    load = capability.get("load") or {}
    if load.get("in_flight_source") != "server":
        raise RuntimeError(f"capability load is not the server's own count: {load!r}")
    if strict and (type(load.get("in_flight")) is not int or load["in_flight"] < 0):
        raise RuntimeError("missing or invalid request count")
    if int(load.get("in_flight") or 0) > 0:
        busy.append(f"{load['in_flight']} request(s) in flight through the facade")
    units = _get(base, "/livestack/residence", timeout).get("units")
    if strict and (not isinstance(units, list) or not units):
        raise RuntimeError("missing residence records")
    for u in units or []:
        if strict and u.get("loading"):
            busy.append(f"{u.get('kind')}: loading")
        q = u.get("queue")
        if not isinstance(q, dict) and isinstance(u.get("busy"), bool):
            # A process-node facade reports a unit `busy` (its worker is serving) rather than
            # a queue; its requests are already in the facade's own in-flight count above.
            if u["busy"]:
                busy.append(f"{u.get('kind')}: busy")
            continue
        if not isinstance(q, dict):
            raise RuntimeError(f"unit {u.get('kind')!r} reports no queue")
        if strict and any(type(q.get(k)) is not int or q[k] < 0 for k in ("in_flight", "waiting")):
            raise RuntimeError("missing or invalid queue activity")
        if int(q.get("in_flight") or 0) or int(q.get("waiting") or 0):
            busy.append(f"{u.get('kind')}: {q.get('in_flight')} in flight, {q.get('waiting')} waiting")
    health, leased = _health(base, timeout, broker, capability)
    if leased:
        (busy if leases is None else leases).append(leased)
    # The SenseNova image worker answers {"ok": true} and has no "status".
    if strict and (health["status"] != "ok" if "status" in health else health.get("ok") is not True):
        raise RuntimeError("facade health is not ok")
    if "requests_open" in load or "requests_open" in health:
        samples = (load.get("requests_open"), health.get("requests_open"))
        if any(type(n) is not int or n < 0 for n in samples):
            raise RuntimeError("missing or invalid open request count")
        if max(samples):
            busy.append(f"{max(samples)} open request(s) through the facade")
    elif "contract" in health and "units" in health and "revision" in health:
        if local_clients(base):
            busy.append("legacy LLM listener has open client connections")
    for name, u in (health.get("units") or {}).items():
        if u.get("loading"):
            busy.append(f"{name}: loading")
    return busy


def _amount(value, name):
    if type(value) not in (int, float) or not 0 <= value < 2**63:
        raise RuntimeError(f"invalid {name}")
    return value


def reload_pressure(base, broker=None):
    """Whether the host could admit a replacement for what is running.

    The local broker already accounts for outstanding task and model claims.
    Linux MemAvailable alone can include tens of GiB promised to other work.
    Use the broker's own monotonic snapshot on this host, never one from a
    remote machine's clock. No state is changed and no resource is reserved.
    """
    residence = _get(base, "/livestack/residence", 5.0)
    units = residence["units"]
    if not isinstance(units, list) or not units:
        raise RuntimeError("no residence records")
    claims = {}
    for unit in units:
        if "queue" not in unit or unit.get("resident") is False:
            continue
        footprint = unit.get("footprint", {})
        if not isinstance(footprint, dict):
            raise RuntimeError("invalid model footprint")
        amount = _amount(footprint.get("ram_bytes", 0), "model RAM")
        if not amount:
            continue
        kind = unit.get("kind")
        if (unit.get("resident") is not True or not isinstance(kind, str)
                or not kind or kind in claims):
            raise RuntimeError("unknown or duplicate resident model")
        held = _amount(unit.get("host_held_bytes", 0), "resident RAM")
        claims[kind] = max(0, amount - held)
    if not claims:
        return None

    broker = broker or "http://127.0.0.1:8799"
    if urllib.parse.urlsplit(broker).hostname not in ("localhost", "127.0.0.1", "::1"):
        raise RuntimeError("check reload capacity through the local broker")
    advert = _get(broker, "/yakgrid/capacity", 5.0)
    if not 0 <= time.monotonic() - _amount(advert.get("as_of"), "capacity timestamp") < 30:
        raise RuntimeError("stale or future broker capacity")
    host, device = residence["host_id"], residence["device_id"]
    if (not isinstance(host, str) or not host or host != advert.get("host")
            or not isinstance(device, str) or not device):
        raise RuntimeError("reload host mismatch")
    cards = [c for c in advert["cards"] if c["device"] == device]
    if len(cards) != 1 or cards[0].get("host") != host:
        raise RuntimeError("missing or ambiguous reload device")
    card = cards[0]
    if card["leased"] is not None:
        return "model reload blocked by a device lease"
    if not isinstance(card["residents"], list) or not set(claims) <= set(card["residents"]):
        raise RuntimeError("broker has not confirmed the resident models")
    free = _amount(advert["hosts"][host]["ram_bytes"], "free host RAM")
    need = sum(claims.values())
    if not free or need > free:
        return (f"model reload needs {need / 2**30:.2f} GiB, "
                f"broker has {free / 2**30:.2f} GiB free")
    return None


def _reload_gate(a, *, final=False):
    if a.unit not in ("yakgrid-llm", "yakgrid-llm.service"):
        return 0
    try:
        pressure = reload_pressure(a.base, a.fence)
        if pressure:
            print(f"safe-restart: REFUSED, {pressure}", flush=True)
            return 3
        # Capacity reads may have taken time. Check the live counters once
        # more before handing the process to the restart command.
        if final and (busy := activity(a.base, broker=a.fence or "http://127.0.0.1:8799", leases=[])):
            print("safe-restart: REFUSED, busy: " + "; ".join(busy), flush=True)
            return 3
    except Exception as exc:
        print(f"safe-restart: REFUSED, cannot verify model reload: {exc}", file=sys.stderr)
        return 2
    return 0


def _post(base: str, path: str, body: dict, timeout: float) -> dict:
    req = urllib.request.Request(base.rstrip("/") + path, data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def open_drain(broker: str, body: dict, timeout: float = 30.0) -> dict:
    """POST a drain; when the answer does not come back in time, find the drain by the token
    in its reason (the broker may have opened it after the caller gave up) and return it,
    so it is never left fencing with nobody to close it. Raises when there is none."""
    token = uuid.uuid4().hex
    body = {**body, "reason": f"{body.get('reason') or 'safe-restart'} [{token}]"}

    def ours(rec):
        # hostd can return another caller's open drain for the same target.
        # Both delivery paths must identify this exact request before taking
        # any action, including a cleanup DELETE or reporting success.
        return (isinstance(rec, dict) and isinstance(rec.get("drain_id"), str)
                and bool(rec["drain_id"]) and rec.get("reason") == body["reason"]
                and rec.get("scope") == body["scope"] and rec.get("target") == body.get("target"))

    try:
        rec = _post(broker, "/yakgrid/drain", body, timeout)
    except urllib.error.HTTPError:
        raise
    except (OSError, ValueError) as first:
        # 2026-12-03, xc-tower-ubuntu: a POST that timed out still opened its drain when the
        # broker got to it, and four nodes stayed fenced for minutes.
        end = time.monotonic() + 120.0
        while time.monotonic() < end:
            try:
                for drain_id in _get(broker, "/yakgrid/admissions", timeout).get("drains") or []:
                    rec = _get(broker, f"/yakgrid/drain/{drain_id}", timeout)
                    if ours(rec) and rec["drain_id"] == drain_id:
                        return rec
            except (OSError, ValueError):
                pass
            time.sleep(5.0)
        raise first
    if not ours(rec):
        raise RuntimeError(f"{body['scope']} drain ownership not confirmed")
    return rec


def drain_broker(broker: str, wait_s: float, poll_s: float, reason: str) -> "tuple[bool, str]":
    """Drain the host broker at ``broker``: (True, drain_id or "") when nothing is waiting
    in it any more, (False, why) when that did not happen within ``wait_s``."""
    try:
        rec = open_drain(broker, {"scope": "broker", "deadline_s": max(1.0, wait_s), "reason": reason})
    except urllib.error.HTTPError as e:
        if e.code != 404:
            return False, f"drain refused: HTTP {e.code}"
        rec = None                    # a broker without the drain endpoint
    except (OSError, ValueError) as e:
        return False, f"could not open a drain: {e}"
    deadline = time.monotonic() + wait_s
    try:
        while True:
            try:
                if rec is not None:
                    rec = _get(broker, f"/yakgrid/drain/{rec['drain_id']}", 10.0)
                    if rec["state"] == "drained":
                        drained = rec["drain_id"]
                        rec = None               # it is the restart's now; do not cancel it
                        return True, drained
                    if rec["state"] != "fencing":
                        return False, f"drain {rec['drain_id']} ended {rec['state']}"
                    busy = rec.get("in_progress")
                else:
                    busy = int(_get(broker, "/yakgrid/admissions", 10.0).get("in_progress") or 0) \
                        if _has_admissions(broker) else None
                    if busy == 0:
                        return True, ""
                    if busy is None:
                        return False, "the broker reports neither a drain nor its admissions"
            except (OSError, ValueError) as e:
                # A slow answer is not a verdict. 2026-12-03, xc-tower-ubuntu at load 24: one
                # 10 s read timeout ended this loop and left the broker fenced, every admission
                # refused, until someone noticed six minutes later.
                busy = f"unknown ({e.__class__.__name__})"
            if time.monotonic() >= deadline:
                return False, f"{busy} admission(s) still in progress after {wait_s:g}s"
            print(f"safe-restart: draining the broker, {busy} admission(s) in progress", flush=True)
            time.sleep(poll_s)
    finally:
        # Whatever ends the wait without handing a drained broker to the restart lifts the
        # fence: a drain this client opened must never outlive it.
        if rec is not None and rec.get("state") in ("fencing", "drained"):
            try:
                req = urllib.request.Request(f"{broker.rstrip('/')}/yakgrid/drain/{rec['drain_id']}",
                                             method="DELETE")
                urllib.request.urlopen(req, timeout=30).read()
            except Exception as e:
                print(f"safe-restart: could not lift drain {rec['drain_id']}: {e}; it lifts at its "
                      f"deadline", file=sys.stderr, flush=True)


def _has_admissions(broker: str) -> bool:
    try:
        _get(broker, "/yakgrid/admissions", 5.0)
        return True
    except Exception:
        return False


def _tell_broker(broker: str) -> None:
    """A model taken off a card for failed loads is tried again once its service was restarted: have
    the broker look now. Best effort; it looks by itself within seconds."""
    try:
        urllib.request.urlopen(urllib.request.Request(broker.rstrip("/") + "/yakgrid/faults/recheck", data=b"{}",
                               headers={"Content-Type": "application/json"}), timeout=15).close()
    except Exception:
        pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base", default="http://127.0.0.1:8188", help="the node's own address")
    ap.add_argument("--unit", default="yakgrid-llm", help="systemd unit to restart")
    ap.add_argument("--wait-s", type=float, default=0.0,
                    help=f"wait up to this long for idle (max {MAX_WAIT_S:g}); 0 = refuse at once")
    ap.add_argument("--quiet-s", type=float, default=10.0,
                    help="idle must hold this long, re-checked every --poll-s, before restarting")
    ap.add_argument("--poll-s", type=float, default=2.0)
    ap.add_argument("--check", action="store_true", help="report only; never restart")
    ap.add_argument("--restart-cmd", default=None,
                    help="override the restart command (default: sudo -n systemctl restart UNIT)")
    ap.add_argument("--ready-timeout-s", type=float, default=240.0)
    ap.add_argument("--broker", default=None,
                    help="restart the host broker at this URL (e.g. http://127.0.0.1:8799) "
                         "through its drain, instead of yakgrid-llm")
    ap.add_argument("--fence", default=None, metavar="BROKER",
                    help="while waiting, fence new admissions for this node at its host broker "
                         "(a node drain, e.g. http://127.0.0.1:8799); needs --node-url")
    ap.add_argument("--node-url", default=None,
                    help="the node's URL as its broker knows it (e.g. http://100.64.0.18:8210/livestack)")
    ap.add_argument("--broker-acts", default=None, metavar="BROKER",
                    help="have the node's host broker drain, restart and verify it (a drain with "
                         "action restart); needs --node-url. The broker reports done/failed.")
    ap.add_argument("--when-done", default=None, metavar="WHY",
                    help="with --broker: when a job holds a card, leave a standing request with the broker, which restarts "
                         "itself once the job is done and before the next one starts (exit 4); needs --by")
    ap.add_argument("--by", default=None, help="who asks, for --when-done")
    a = ap.parse_args(argv)
    if a.when_done and not (a.broker and a.by):
        ap.error("--when-done goes with --broker and --by")
    if not all(0 <= v <= MAX_WAIT_S for v in (a.wait_s, a.quiet_s, a.poll_s, a.ready_timeout_s)):
        print(f"safe-restart: invalid time bounds (0 to {MAX_WAIT_S:g} seconds)", file=sys.stderr)
        return 2
    if a.broker:
        return restart_broker(a)
    if a.broker_acts:
        return restart_by_broker(a)
    if a.fence and not a.node_url:
        print("safe-restart: --fence needs --node-url", file=sys.stderr)
        return 2
    if refusal := _reload_gate(a):
        return refusal
    drain = None
    if a.fence:
        # Without a fence a busy node may never go idle: new work keeps arriving while the
        # old finishes. The node drain defers new admissions for this node's kinds (callers
        # ask again within their budgets) until the restart is done or this client gives up.
        try:
            drain = open_drain(a.fence, {
                "scope": "node", "target": a.node_url, "reason": f"restart {a.unit}",
                "deadline_s": min(3600.0, a.wait_s + a.quiet_s + a.ready_timeout_s + 60)})
        except Exception as e:
            print(f"safe-restart: REFUSED, cannot fence {a.node_url} at {a.fence}: {e}", file=sys.stderr)
            return 2
        print(f"safe-restart: node fenced at its broker (drain {drain['drain_id']}, kinds "
              f"{drain.get('kinds')})", flush=True)
    outcome = "cancelled"
    try:
        code = _restart_node(a)
        if code == 0 and not a.check:
            outcome = "done"
        return code
    finally:
        if drain is not None:
            try:
                req = urllib.request.Request(
                    f"{a.fence.rstrip('/')}/yakgrid/drain/{drain['drain_id']}?outcome={outcome}",
                    method="DELETE")
                urllib.request.urlopen(req, timeout=30).read()
                print(f"safe-restart: fence lifted ({outcome})", flush=True)
            except Exception as e:
                print(f"safe-restart: could not lift drain {drain['drain_id']}: {e}; it lifts at "
                      f"its deadline", file=sys.stderr, flush=True)


def _answers(base):
    """Raises unless /health answers. A card leased to another job does not make a service one that is down."""
    try:
        _get(base, "/health", 3.0)
    except urllib.error.HTTPError as e:
        if e.code != 503 or json.loads(e.read()).get("status") != "device_busy":
            raise


def _restart_node(a) -> int:
    deadline = time.monotonic() + a.wait_s
    idle_since = None
    broker = a.fence or "http://127.0.0.1:8799"
    while True:
        leases = []
        try:
            busy = activity(a.base, broker=broker, leases=leases)
        except Exception as e:
            print(f"safe-restart: REFUSED, cannot read the node at {a.base}: {e}", file=sys.stderr)
            return 2
        now = time.monotonic()
        if busy:
            idle_since = None
            if now >= deadline:
                print("safe-restart: REFUSED, busy: " + "; ".join(busy), file=sys.stderr)
                return 3
            print("safe-restart: waiting, busy: " + "; ".join(busy), flush=True)
        else:
            idle_since = idle_since if idle_since is not None else now
            if now - idle_since >= a.quiet_s:
                break
        time.sleep(a.poll_s)

    if leases:
        print(f"safe-restart: {leases[0]}; the service itself is idle", flush=True)
    if refusal := _reload_gate(a, final=True):
        return refusal
    if a.check:
        print(f"safe-restart: idle for {a.quiet_s:g}s (check only, not restarted)")
        return 0
    cmd = shlex.split(a.restart_cmd) if a.restart_cmd else ["sudo", "-n", "systemctl", "restart", a.unit]
    print(f"safe-restart: idle for {a.quiet_s:g}s; running {' '.join(cmd)}", flush=True)
    started = time.monotonic()
    if subprocess.run(cmd).returncode != 0:
        print("safe-restart: restart command FAILED", file=sys.stderr)
        return 2
    while time.monotonic() - started < a.ready_timeout_s:
        try:
            _answers(a.base)
            print(f"safe-restart: restarted; /health answers after {time.monotonic() - started:.0f}s")
            _tell_broker(a.broker or "http://127.0.0.1:8799")
            return 0
        except Exception:
            time.sleep(1.0)
    print(f"safe-restart: restarted but /health did not answer within {a.ready_timeout_s:g}s",
          file=sys.stderr)
    return 2


def restart_by_broker(a) -> int:
    """The drain client (openspec 2.5): the broker fences the node, waits for its work to
    finish, restarts its service, verifies it and closes the drain. This only asks and waits."""
    if not a.node_url:
        print("safe-restart: --broker-acts needs --node-url", file=sys.stderr)
        return 2
    if a.check:
        print("safe-restart: --check is not used with --broker-acts (the broker checks)", file=sys.stderr)
        return 2
    try:
        rec = open_drain(a.broker_acts, {"scope": "node", "target": a.node_url, "action": "restart",
                                         "reason": f"restart {a.unit}",
                                         "deadline_s": max(1.0, min(3600.0, a.wait_s or 600.0)),
                                         "ready_timeout_s": a.ready_timeout_s})
    except urllib.error.HTTPError as e:
        print(f"safe-restart: REFUSED by the broker: HTTP {e.code} {e.read()[:300].decode(errors='replace')}",
              file=sys.stderr)
        return 2
    except (OSError, ValueError, RuntimeError) as e:
        print(f"safe-restart: REFUSED, could not open a drain: {e}", file=sys.stderr)
        return 2
    print(f"safe-restart: the broker drains {a.node_url} (drain {rec['drain_id']}, service "
          f"{rec.get('service')})", flush=True)
    end = time.monotonic() + (a.wait_s or 600.0) + a.ready_timeout_s + 120
    last = None
    while time.monotonic() < end:
        try:
            rec = _get(a.broker_acts, f"/yakgrid/drain/{rec['drain_id']}", 30.0)
        except (OSError, ValueError):
            time.sleep(a.poll_s)
            continue
        if rec["state"] != last:
            last = rec["state"]
            print(f"safe-restart: {last}" + (f" ({rec.get('node_busy')})" if rec.get("node_busy") else ""),
                  flush=True)
        if rec["state"] == "done":
            return 0
        if rec["state"] in ("failed", "rolled_back", "timeout", "interrupted", "cancelled"):
            print(f"safe-restart: {rec['state']}: {rec.get('why') or rec.get('blocked_by') or ''}",
                  file=sys.stderr)
            return 3 if rec["state"] == "timeout" else 2
        time.sleep(a.poll_s)
    print("safe-restart: the broker did not finish in time; the drain stays the broker's", file=sys.stderr)
    return 2


_HOSTD = "livestack-hostd.service"
_STOP_EDGES = ("RequiredBy", "BoundBy", "ConsistsOf", "PropagatesStopTo")
_MAX_LINKED = 8
_ON_DEMAND = "#on-demand"


def _service_info(names):
    fields = ("Id", "MainPID", "ActiveState", "Triggers", *_STOP_EDGES)
    raw = subprocess.check_output(
        ["systemctl", "show", "--property=" + ",".join(fields), "--", *sorted(names)],
        text=True, timeout=5)
    rows = {}
    for block in raw.strip().split("\n\n"):
        row = dict(line.split("=", 1) for line in block.splitlines())
        if row.get("Id", "").endswith(".socket"):
            row.setdefault("MainPID", "0")      # systemd holds a socket itself and prints no process
        if set(row) != set(fields):
            raise RuntimeError("incomplete service manager evidence")
        rows[row["Id"]] = row
    if set(rows) != set(names):
        raise RuntimeError("unresolved service dependency")
    return rows


def _dependent_services(root=_HOSTD):
    """List the active services a broker restart also stops, including indirect ones."""
    pending, seen, active = {root}, set(), {}
    while pending:
        if len(seen | pending) > _MAX_LINKED + 1:
            raise RuntimeError("restart dependency graph exceeds the service bound")
        if any(not name.endswith((".service", ".socket")) or name.startswith("-") for name in pending):
            raise RuntimeError("unrecognized restart dependency")
        facts = _service_info(pending)
        seen.update(pending)
        pending = set()
        for name, row in facts.items():
            if row["ActiveState"] == "inactive" and name != root:
                continue
            socket = name.endswith(".socket")   # does no work itself; the service it starts may
            if row["ActiveState"] != "active" or (not socket and int(row["MainPID"]) <= 1):
                raise RuntimeError(f"cannot establish main process for {name}")
            if socket:
                pending.update(set(row["Triggers"].split()) - seen)
            elif name != root:
                active[name] = int(row["MainPID"])
            for edge in _STOP_EDGES:
                pending.update(set(row.get(edge, "").split()) - seen)
    return active


def _local_ports(addresses=("0.0.0.0", "127.0.0.1", "*", "[::]")):
    # A port number alone is not a service identity. Shared sockets or a
    # hidden owner must not allow an unrelated process to vouch for a facade.
    raw = subprocess.check_output(["ss", "-Hltpn"], text=True, timeout=5)
    table = {}
    for line in raw.splitlines():
        fields = line.split()
        if len(fields) < 5 or fields[0] != "LISTEN":
            continue
        address, _, port = fields[3].rpartition(":")
        if address in addresses and port.isdecimal():
            owners = {int(pid) for pid in re.findall(r"\bpid=(\d+)", line)}
            table.setdefault(int(port), set()).update(owners or {None})
    return table


def _sidecar(name, pid, parents, owners):
    """The address of a helper that only a verified facade's service uses, or None.

    A sidecar (CosyVoice under polytts) announces nothing to the broker. It counts as one
    only when it, or the socket that starts it, is PartOf a service already verified here and
    it has a single listener, on loopback. Its own open connections then say whether it is
    working (`local_clients`). One started by a socket need not be back after a restart."""
    parts = {n for row in _service_info(parents).values() for n in row["ConsistsOf"].split()} if parents else set()
    on_demand = False
    if name not in parts:
        sockets = {n for n in parts if n.endswith(".socket")}
        on_demand = bool(sockets) and any(name in row["Triggers"].split() for row in _service_info(sockets).values())
        if not on_demand:
            return None
    ports = [p for p, who in owners.items() if pid in who]
    # systemd (1) keeps its own handle on a socket it passed on.
    allowed = ({pid}, {1, pid}) if on_demand else ({pid},)
    if len(ports) != 1 or _local_ports(("127.0.0.1",)).get(ports[0]) not in allowed:
        return None
    return f"sidecar://127.0.0.1:{ports[0]}" + (_ON_DEMAND if on_demand else "")


def must_return(deps):
    """The services that have to answer again after a restart, with their addresses."""
    return {name: url for name, (_, url) in deps.items() if not url.endswith(_ON_DEMAND)}


def _dependencies(broker, root=_HOSTD):
    services = _dependent_services() if root == _HOSTD else _dependent_services(root)
    if not services:
        return {}
    # The peer catalog is a source of port numbers only. Probe loopback and
    # require a single listening socket owned by this service's MainPID.
    registered = set()
    for peer in _get(broker, "/peers", 5)["peers"]:
        url = urllib.parse.urlsplit(peer["peer"])
        if url.scheme == "http" and url.path.rstrip("/") == "/livestack" and url.port:
            registered.add(url.port)
    owners = _local_ports()
    result, unmatched = {}, {}
    for name, pid in services.items():
        ports = [p for p in registered if owners.get(p) == {pid}]
        if len(ports) == 1:
            result[name] = (pid, f"http://127.0.0.1:{ports[0]}")
        else:
            unmatched[name] = pid
    facades = set(result)
    for name, pid in unmatched.items():
        url = _sidecar(name, pid, facades, owners)
        if url is None:
            raise RuntimeError(f"no unique registered local listener for {name}")
        result[name] = (pid, url)
    return result


def _dependent_activity(deps, broker=None):
    busy = []
    for name, (_, url) in deps.items():
        try:
            if url.startswith("sidecar:"):
                if local_clients(url):
                    busy.append(f"{name}: open connection")
                continue
            busy.extend(f"{name}: {why}" for why in activity(url, timeout=3, strict=True, broker=broker))
        except Exception as e:
            raise RuntimeError(f"{name} activity unreadable: {e}") from e
    return busy


def dependent_work(broker, root=_HOSTD):
    """What the linked services are doing for callers of their own (a card's lease is the broker's to know)."""
    return [why for why in _dependent_activity(_dependencies(broker, root), broker) if LEASED not in why]


def leased_cards(broker):
    """Jobs that hold a whole card here. They live through a restart only if it is short: a runner gives
    a silent broker 20 s. A broker without the list is asked nothing, as before."""
    try:
        rows = _get(broker, "/yakgrid/device-leases", 10.0)["device_leases"]
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return []
        raise
    return [f"{r['device_id']}: {LEASED} by {r['owner']}" for r in rows]


def _cancel_broker_drain(broker, drain):
    req = urllib.request.Request(f"{broker.rstrip('/')}/yakgrid/drain/{drain}?outcome=cancelled",
                                 method="DELETE")
    urllib.request.urlopen(req, timeout=10).read()


def _idle_dependencies(a, deadline):
    deps = _dependencies(a.broker)
    quiet = None
    while True:
        busy = leased_cards(a.broker) or _dependent_activity(deps, a.broker)
        now = time.monotonic()
        if busy:
            quiet = None
            if now >= deadline:
                raise BlockingIOError("; ".join(busy))
        else:
            if not deps:
                return {}
            quiet = quiet if quiet is not None else now
            if now - quiet >= a.quiet_s:
                print(f"safe-restart: idle dependents: {', '.join(sorted(deps))}", flush=True)
                return deps
        # --wait-s bounds waiting for busy work to finish. The separate
        # quiet interval starts only once idle was observed, even if the
        # initial graph and HTTP reads took longer than that interval.
        # Any new activity after the wait deadline still refuses above.
        until = deadline if quiet is None else quiet + a.quiet_s
        time.sleep(min(a.poll_s, max(.01, until - now)))
        if _dependencies(a.broker) != deps:
            raise RuntimeError("restart dependencies changed during idle check")


def _when_done(a) -> int:
    """A job holds a card: the broker can keep the request and restart once the job is done."""
    if not a.when_done:
        print("safe-restart: the broker can do it itself once that work is done, before the next job starts. Run this again "
              "with --when-done 'WHY' --by YOU, or: python -m livestack_node.restarts ask --by YOU --why WHY", file=sys.stderr)
        return 3
    try:
        r = _post(a.broker, "/yakgrid/restarts", {"by": a.by, "why": a.when_done}, 60.0)
    except urllib.error.HTTPError as e:
        print("safe-restart: this broker's release does not know standing requests" if e.code == 404 else
              f"safe-restart: the broker refused the request: {e.read(500).decode(errors='replace')}", file=sys.stderr)
        return 3
    except (OSError, ValueError) as e:
        print(f"safe-restart: the broker did not take the request: {e}", file=sys.stderr)
        return 2
    print(f"safe-restart: {'asked for already' if r.get('already') else 'asked'}: {r['id']}  {r['says']}")
    return 4


def restart_broker(a) -> int:
    deadline = time.monotonic() + a.wait_s
    try:
        deps = _idle_dependencies(a, deadline)
        if a.check:
            n = _get(a.broker, "/yakgrid/admissions", 10.0)
            print(f"safe-restart: broker admissions {n}")
            return 0
        ok, why = drain_broker(a.broker, max(0.0, deadline - time.monotonic()), a.poll_s, "safe-restart")
        if not ok:
            raise BlockingIOError(why)
        if deps and not why:
            raise RuntimeError("linked services require a named broker drain")
        acted = False
        try:
            if _dependencies(a.broker) != deps:
                raise RuntimeError("restart dependencies changed during broker drain")
            busy = leased_cards(a.broker) or _dependent_activity(deps, a.broker)
            if busy:
                raise BlockingIOError("; ".join(busy))
            if why:
                state = _get(a.broker, f"/yakgrid/drain/{why}", 5)
                if state["state"] != "drained" or state["drain_id"] != why:
                    raise RuntimeError("broker drain is no longer held")
            cmd = shlex.split(a.restart_cmd) if a.restart_cmd else [
                "sudo", "-n", "systemctl", "restart", "livestack-hostd"]
            print(f"safe-restart: broker drained{' (' + why + ')' if why else ''}; "
                  f"running {' '.join(cmd)}", flush=True)
            if subprocess.run(cmd).returncode != 0:
                raise RuntimeError("restart command FAILED")
            acted = True
        finally:
            if why and not acted:
                _cancel_broker_drain(a.broker, why)
    except BlockingIOError as e:
        print(f"safe-restart: REFUSED, busy: {e}", file=sys.stderr)
        if LEASED in str(e) and not a.check:
            return _when_done(a)
        return 3
    except Exception as e:
        print(f"safe-restart: REFUSED, {e}", file=sys.stderr)
        return 2

    deadline = time.monotonic() + a.ready_timeout_s
    error = "no readiness sample"
    while time.monotonic() < deadline:
        try:
            status = _get(a.broker, "/yakgrid/admissions", 3.0)
            if why and why in status["drains"]:
                raise RuntimeError("broker drain still held")
            current = _dependencies(a.broker)
            if must_return(current) != must_return(deps):
                raise RuntimeError("dependent services have not returned")
            _dependent_activity(current, a.broker)  # New work after handover is allowed.
            print("safe-restart: broker and dependent services answering")
            return 0
        except Exception as e:
            error = str(e)
            time.sleep(max(0, min(1.0, deadline - time.monotonic())))
    print(f"safe-restart: readiness check failed: {error}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
