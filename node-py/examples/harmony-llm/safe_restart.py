#!/usr/bin/env python3
"""Restart harmony-llm only when nothing is in flight. The only sanctioned way to restart it.

2026-12-02: two restarts judged "idle" from the journal (no `POST /v1` lines in 90 s)
cut a live story run: a critic call on one node got a 503, and another node refused
connections for 100 s. An access-log line is written when a response STARTS, so a long
generation that began earlier is invisible to it, and a request this node forwarded to a
peer never appears in a local queue at all. The node itself knows; this asks it:

* `GET /livestack/capability` -> `load.in_flight` with `in_flight_source: "server"`: every
  request the facade is proxying, forwarded ones included (`_busy` in server.py);
* `GET /livestack/residence` -> each unit's `queue.in_flight` / `queue.waiting`;
* `GET /health` -> each unit's `loading` (a load someone is waiting on).

Busy is refused. Unreadable is refused too (never "probably idle"). Idle must hold for
`--quiet-s` of consecutive checks before the restart, which narrows (does not close) the
race with a request arriving in between. `--wait-s` waits, bounded, for idle.

`--broker URL` restarts the HOST BROKER (livestack-hostd) instead, through Harmony's drain:
`POST /harmony/drain` fences new admissions (callers are told to ask again), the
admissions already waiting inside the broker finish, and only a `drained` broker is
restarted. A broker that predates the drain endpoint is waited on until
`GET /harmony/admissions` reads 0 in progress. A restart that dropped waiting admissions
cut a FLUX painting on 2026-12-02.

`--fence BROKER --node-url URL` also fences the node at its host broker while waiting (a
node drain, closed `done` after the restart, `cancelled` otherwise). It works for
process-node facades too: they report a unit `busy` instead of a queue.

`--broker-acts BROKER --node-url URL` hands the whole restart to the node's host broker (a
drain with action restart: fence, wait for the node's work, restart its service, verify) and
reports what it says. This is the default way to restart a process node now.

Exit: 0 restarted (or idle, with --check), 3 busy, 2 unreadable or restart failed.
"""
import argparse
import json
import shlex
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


def activity(base: str, timeout: float = 5.0) -> "list[str]":
    """What is in flight on the node, as reasons; [] means idle. Raises if unreadable."""
    busy = []
    load = (_get(base, "/livestack/capability", timeout).get("load") or {})
    if load.get("in_flight_source") != "server":
        raise RuntimeError(f"capability load is not the server's own count: {load!r}")
    if int(load.get("in_flight") or 0) > 0:
        busy.append(f"{load['in_flight']} request(s) in flight through the facade")
    for u in _get(base, "/livestack/residence", timeout).get("units") or []:
        q = u.get("queue")
        if not isinstance(q, dict) and isinstance(u.get("busy"), bool):
            # A process-node facade reports a unit `busy` (its worker is serving) rather than
            # a queue; its requests are already in the facade's own in-flight count above.
            if u["busy"]:
                busy.append(f"{u.get('kind')}: busy")
            continue
        if not isinstance(q, dict):
            raise RuntimeError(f"unit {u.get('kind')!r} reports no queue")
        if int(q.get("in_flight") or 0) or int(q.get("waiting") or 0):
            busy.append(f"{u.get('kind')}: {q.get('in_flight')} in flight, {q.get('waiting')} waiting")
    for name, u in (_get(base, "/health", timeout).get("units") or {}).items():
        if u.get("loading"):
            busy.append(f"{name}: loading")
    return busy


def _post(base: str, path: str, body: dict, timeout: float) -> dict:
    req = urllib.request.Request(base.rstrip("/") + path, data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def open_drain(broker: str, body: dict, timeout: float = 30.0) -> dict:
    """POST a drain; when the answer does not come back in time, find the drain by the token
    in its reason (the broker may have opened it after the caller gave up) and return it,
    so it is never left fencing with nobody to close it. Raises when there is none."""
    token = uuid.uuid4().hex[:8]
    body = {**body, "reason": f"{body.get('reason') or 'safe-restart'} [{token}]"}
    try:
        return _post(broker, "/harmony/drain", body, timeout)
    except urllib.error.HTTPError:
        raise
    except (OSError, ValueError) as first:
        # 2026-12-03, xc-tower-ubuntu: a POST that timed out still opened its drain when the
        # broker got to it, and four nodes stayed fenced for minutes.
        end = time.monotonic() + 120.0
        while time.monotonic() < end:
            try:
                for drain_id in _get(broker, "/harmony/admissions", timeout).get("drains") or []:
                    rec = _get(broker, f"/harmony/drain/{drain_id}", timeout)
                    if f"[{token}]" in (rec.get("reason") or ""):
                        return rec
            except (OSError, ValueError):
                pass
            time.sleep(5.0)
        raise first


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
                    rec = _get(broker, f"/harmony/drain/{rec['drain_id']}", 10.0)
                    if rec["state"] == "drained":
                        drained = rec["drain_id"]
                        rec = None               # it is the restart's now; do not cancel it
                        return True, drained
                    if rec["state"] != "fencing":
                        return False, f"drain {rec['drain_id']} ended {rec['state']}"
                    busy = rec.get("in_progress")
                else:
                    busy = int(_get(broker, "/harmony/admissions", 10.0).get("in_progress") or 0) \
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
                req = urllib.request.Request(f"{broker.rstrip('/')}/harmony/drain/{rec['drain_id']}",
                                             method="DELETE")
                urllib.request.urlopen(req, timeout=30).read()
            except Exception as e:
                print(f"safe-restart: could not lift drain {rec['drain_id']}: {e}; it lifts at its "
                      f"deadline", file=sys.stderr, flush=True)


def _has_admissions(broker: str) -> bool:
    try:
        _get(broker, "/harmony/admissions", 5.0)
        return True
    except Exception:
        return False


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base", default="http://127.0.0.1:8188", help="the node's own address")
    ap.add_argument("--unit", default="harmony-llm", help="systemd unit to restart")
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
                         "through its drain, instead of harmony-llm")
    ap.add_argument("--fence", default=None, metavar="BROKER",
                    help="while waiting, fence new admissions for this node at its host broker "
                         "(a node drain, e.g. http://127.0.0.1:8799); needs --node-url")
    ap.add_argument("--node-url", default=None,
                    help="the node's URL as its broker knows it (e.g. http://100.64.0.18:8210/livestack)")
    ap.add_argument("--broker-acts", default=None, metavar="BROKER",
                    help="have the node's host broker drain, restart and verify it (a drain with "
                         "action restart); needs --node-url. The broker reports done/failed.")
    a = ap.parse_args(argv)
    if a.broker:
        return restart_broker(a)
    if a.broker_acts:
        return restart_by_broker(a)
    if not 0 <= a.wait_s <= MAX_WAIT_S:
        print(f"safe-restart: --wait-s must be between 0 and {MAX_WAIT_S:g}", file=sys.stderr)
        return 2
    if a.fence and not a.node_url:
        print("safe-restart: --fence needs --node-url", file=sys.stderr)
        return 2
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
                    f"{a.fence.rstrip('/')}/harmony/drain/{drain['drain_id']}?outcome={outcome}",
                    method="DELETE")
                urllib.request.urlopen(req, timeout=30).read()
                print(f"safe-restart: fence lifted ({outcome})", flush=True)
            except Exception as e:
                print(f"safe-restart: could not lift drain {drain['drain_id']}: {e}; it lifts at "
                      f"its deadline", file=sys.stderr, flush=True)


def _restart_node(a) -> int:
    deadline = time.monotonic() + a.wait_s
    idle_since = None
    while True:
        try:
            busy = activity(a.base)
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
            _get(a.base, "/health", 3.0)
            print(f"safe-restart: restarted; /health answers after {time.monotonic() - started:.0f}s")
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
    except (OSError, ValueError) as e:
        print(f"safe-restart: REFUSED, could not open a drain: {e}", file=sys.stderr)
        return 2
    print(f"safe-restart: the broker drains {a.node_url} (drain {rec['drain_id']}, service "
          f"{rec.get('service')})", flush=True)
    end = time.monotonic() + (a.wait_s or 600.0) + a.ready_timeout_s + 120
    last = None
    while time.monotonic() < end:
        try:
            rec = _get(a.broker_acts, f"/harmony/drain/{rec['drain_id']}", 30.0)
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


def restart_broker(a) -> int:
    if a.check:
        n = _get(a.broker, "/harmony/admissions", 10.0) if _has_admissions(a.broker) else {}
        print(f"safe-restart: broker admissions {n}")
        return 0
    ok, why = drain_broker(a.broker, a.wait_s, a.poll_s, "safe-restart")
    if not ok:
        print(f"safe-restart: REFUSED, {why}", file=sys.stderr)
        return 3
    cmd = shlex.split(a.restart_cmd) if a.restart_cmd else ["sudo", "-n", "systemctl", "restart",
                                                            "livestack-hostd"]
    print(f"safe-restart: broker drained{' (' + why + ')' if why else ''}; running {' '.join(cmd)}",
          flush=True)
    started = time.monotonic()
    if subprocess.run(cmd).returncode != 0:
        print("safe-restart: restart command FAILED", file=sys.stderr)
        return 2
    while time.monotonic() - started < a.ready_timeout_s:
        try:
            _get(a.broker, "/harmony/admissions", 3.0)
            print(f"safe-restart: broker restarted; answering after {time.monotonic() - started:.0f}s")
            return 0
        except Exception:
            time.sleep(1.0)
    print("safe-restart: broker restarted but did not answer", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
