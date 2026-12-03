"""Durable drain records for the host broker (openspec harmony-drain-restart).

A drain fences new admissions for a SCOPE, lets the ones in progress finish, and reports
`drained`; whoever asked then acts (restarts the broker or a node) and closes it. Scopes:

* ``broker``: every admission. Closed by the restart itself: a broker that starts and finds
  its own drain `drained` records it `done`; one still `fencing` (it went down before its
  admissions finished) records it `interrupted`.
* ``unit``: admissions for one unit kind (``target`` is the kind).
* ``node``: admissions for the kinds one node serves (``target`` its URL; the kinds are
  fixed when the drain starts).

A unit or node drain SURVIVES a broker restart, still fencing: the node it guards may be
mid-restart when the broker restarts too. It ends when its requester closes it (`done` or
`cancelled`) or at its deadline (`timeout`; a drain never acts by itself). Records are one
JSON file, rewritten atomically; the last ``KEEP`` closed drains are kept for reading.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from typing import Callable, Dict, Iterable, List, Optional

OPEN = ("fencing", "drained", "acting", "verifying")
ACTING = ("acting", "verifying")
SCOPES = ("broker", "unit", "node")
KEEP = 50


def default_path() -> str:
    d = os.environ.get("LIVESTACK_LEDGER_DIR") or os.path.expanduser("~/.cache/livestack")
    return os.path.join(d, "drains.json")


class DrainStore:
    def __init__(self, path: Optional[str] = None, clock: Callable[[], float] = time.time):
        self.path = path or default_path()
        self.clock = clock
        self._lock = threading.Lock()
        self.records: Dict[str, dict] = {}
        try:
            with open(self.path) as fh:
                self.records = {r["drain_id"]: r for r in json.load(fh) if isinstance(r, dict)}
        except (OSError, ValueError, KeyError, TypeError):
            self.records = {}

    def _save(self) -> None:
        closed = sorted((r for r in self.records.values() if r["state"] not in OPEN),
                        key=lambda r: r.get("ended") or 0)[:-KEEP]
        for r in closed:
            self.records.pop(r["drain_id"], None)
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = f"{self.path}.{os.getpid()}.tmp"
        with open(tmp, "w") as fh:
            json.dump(list(self.records.values()), fh)
        os.replace(tmp, self.path)

    def recover(self) -> List[dict]:
        """At broker start: close broker drains (the restart they were for has happened).
        Returns the drains it closed, so their owners can be told."""
        closed = []
        with self._lock:
            for r in self.records.values():
                if r["scope"] == "broker" and r["state"] in OPEN:
                    # `drained`: the caller restarted it; `acting`: it restarted itself.
                    r["state"] = "done" if r["state"] in ("drained",) + ACTING else "interrupted"
                    r["ended"] = self.clock()
                    closed.append(dict(r))
                elif r["state"] in ACTING:
                    # A node action this broker was carrying out when it went down: its
                    # outcome is unknown, so the fence is lifted and that is said.
                    r["state"] = "interrupted"
                    r["why"] = "the broker restarted while carrying out the action"
                    r["ended"] = self.clock()
                    closed.append(dict(r))
            if closed:
                self._save()
        return closed

    def start(self, scope: str, target: Optional[str], kinds: Iterable[str], reason: str,
              deadline_s: float, owner: Optional[str], **action) -> dict:
        now = self.clock()
        rec = {"drain_id": uuid.uuid4().hex[:12], "scope": scope, "target": target,
               "kinds": sorted(set(kinds)), "state": "fencing", "reason": reason,
               "owner": owner, "started": now, "deadline": now + deadline_s,
               "notified": [], "refused_owners": [], **action}
        with self._lock:
            self.records[rec["drain_id"]] = rec
            self._save()
        return dict(rec)

    def open_matching(self, scope: str, target: Optional[str]) -> Optional[dict]:
        for r in self.records.values():
            if r["state"] in OPEN and r["scope"] == scope and r.get("target") == target:
                return r
        return None

    def fence_for(self, kind: str) -> Optional[dict]:
        """The open drain that fences an admission for ``kind``, if any."""
        for r in self.records.values():
            if r["state"] in OPEN and (r["scope"] == "broker" or kind in r.get("kinds") or ()):
                return r
        return None

    def update(self, drain_id: str, **fields) -> Optional[dict]:
        with self._lock:
            r = self.records.get(drain_id)
            if r is None:
                return None
            r.update(fields)
            if fields.get("state") and fields["state"] not in OPEN:
                r.setdefault("ended", self.clock())
            self._save()
            return dict(r)

    def note_refused(self, drain_id: str, owner: Optional[str]) -> None:
        r = self.records.get(drain_id)
        if r is not None and owner and owner not in r["refused_owners"]:
            with self._lock:
                r["refused_owners"].append(owner)
                self._save()


def notify(event: str, drain: dict, owners: Iterable[str]) -> None:
    """Tell the owners of work in a drain's scope (spec: "Affected owners are told").
    `LIVESTACK_DRAIN_NOTIFY_CMD` is run with one JSON document on stdin, {event, drain,
    owners}; the host decides how to reach them (a Benchday mailbox, a log). Unset, the
    broker only logs. Never blocks the drain: the command runs detached."""
    owners = sorted({o for o in owners if o})
    doc = {"event": event, "drain": drain, "owners": owners}
    print(f"[harmony] drain {drain['drain_id']} {event}: owners {owners or 'none'}", flush=True)
    cmd = os.environ.get("LIVESTACK_DRAIN_NOTIFY_CMD")
    if not cmd or not owners:
        return
    import subprocess
    try:
        p = subprocess.Popen(cmd, shell=True, stdin=subprocess.PIPE,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        p.stdin.write(json.dumps(doc).encode())
        p.stdin.close()
    except OSError as e:
        print(f"[harmony] drain notify failed: {e}", flush=True)
