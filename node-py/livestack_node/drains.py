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

from functools import lru_cache
import json
import math
import os
import stat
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


# A serving process is only a reader of hostd's atomic snapshots. A DrainStore
# instance in the facade would both hide a corrupt ledger and miss new writes.
MAX_SNAPSHOT = 1 << 20
CLOSED = ("cancelled", "done", "timeout", "failed", "rolled_back", "interrupted")


class DrainSnapshotError(Exception):
    """There is a ledger but we cannot establish whether the unit is fenced."""


@lru_cache(maxsize=1)
def _snapshot(path, revision):
    # The key is from stat before open. A replacement in between gives this
    # request the newer snapshot. The next stat misses the obsolete key.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as reader:
        if not stat.S_ISREG(os.fstat(reader.fileno()).st_mode):
            raise DrainSnapshotError("invalid drain ledger type")
        data = reader.read(MAX_SNAPSHOT + 1)
    if len(data) > MAX_SNAPSHOT:
        raise DrainSnapshotError("drain ledger too large")
    rows = json.loads(data)
    if not isinstance(rows, list):
        raise DrainSnapshotError("invalid drain ledger")
    active = []
    for r in rows:
        if not isinstance(r, dict) or not isinstance(r.get("state"), str):
            raise DrainSnapshotError("invalid drain record")
        if r["state"] in CLOSED:
            continue
        if r["state"] not in OPEN:
            raise DrainSnapshotError("unknown drain state")
        scope, target, deadline = r.get("scope"), r.get("target"), r.get("deadline")
        if (scope not in SCOPES or not isinstance(r.get("drain_id"), str) or not r["drain_id"]
                or (scope != "broker" and (not isinstance(target, str) or not target))
                or type(deadline) not in (int, float) or not math.isfinite(deadline)):
            raise DrainSnapshotError("invalid active drain")
        active.append(r)
    return tuple(active)


def serving_fence(node: str, kind: str) -> Optional[dict]:
    """Read the local host ledger just before entering a resident queue.

    A broker-only restart fences model loads. Already resident service can
    continue. A node restart covers its queues even if its catalog has changed.
    """
    path = default_path()
    try:
        try:
            st = os.stat(path)
        except FileNotFoundError:
            return None  # a broker that has never drained has no ledger yet
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_SNAPSHOT:
            raise DrainSnapshotError("invalid or oversized drain ledger")
        rows = _snapshot(path, (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size))
    except (OSError, ValueError, OverflowError, RecursionError) as exc:
        raise DrainSnapshotError("unreadable drain ledger") from exc
    now = time.time()
    for r in rows:
        if r["state"] not in ACTING and now >= r["deadline"]:
            continue
        if ((r["scope"] == "node" and r["target"].rstrip("/") == node.rstrip("/"))
                or (r["scope"] == "unit" and r["target"] == kind)):
            return {"error": "draining", "drain_id": r["drain_id"], "retry_after_s": 5,
                    "reason": str(r.get("reason") or "a restart")[:256]}
    return None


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
