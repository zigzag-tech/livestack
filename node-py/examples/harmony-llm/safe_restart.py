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

Exit: 0 restarted (or idle, with --check), 3 busy, 2 unreadable or restart failed.
"""
import argparse
import json
import shlex
import subprocess
import sys
import time
import urllib.request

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
        if not isinstance(q, dict):
            raise RuntimeError(f"unit {u.get('kind')!r} reports no queue")
        if int(q.get("in_flight") or 0) or int(q.get("waiting") or 0):
            busy.append(f"{u.get('kind')}: {q.get('in_flight')} in flight, {q.get('waiting')} waiting")
    for name, u in (_get(base, "/health", timeout).get("units") or {}).items():
        if u.get("loading"):
            busy.append(f"{name}: loading")
    return busy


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
    a = ap.parse_args(argv)
    if not 0 <= a.wait_s <= MAX_WAIT_S:
        print(f"safe-restart: --wait-s must be between 0 and {MAX_WAIT_S:g}", file=sys.stderr)
        return 2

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


if __name__ == "__main__":
    sys.exit(main())
