"""snapshots.py — the exact state `plan()` decided on, stored so it can be re-run.

A ledger row for an eviction said what was evicted and why, and nothing about
the footprints, capacities or measured free memory the planner had in hand, so
nobody could re-run the decision to ask whether it was right.
`scheduler-policy-routine` design §10 names that as the blocker for tuning
placement at all. This stores the `WorldState` (and the `PlannerPolicy`) once
per distinct state, content-addressed, and every action row of that plan points
at it.

Bound (benchday rule 10): the store deletes oldest-first past a byte cap, and
past a count or configured age limit. The broker coalesces retention work off
its planning thread. Identical states share one file, so a 5-second reconcile
loop that sees nothing change adds nothing.
Stdlib only (gzip), like the rest of the package.
"""
from __future__ import annotations

import dataclasses
import enum
import gzip
import hashlib
import json
import os
import stat
import tempfile
import threading
import time
import weakref
from typing import Callable, Optional, Tuple

from .planner import (Defer, Device, Evict, Grant, Load, Placement, PlannerPolicy, Plan,
                      Request, Residency, Unit, WorldState, Yield)


def _plain(v):
    if isinstance(v, enum.Enum):
        return int(v.value) if isinstance(v.value, int) else v.value
    if dataclasses.is_dataclass(v) and not isinstance(v, type):
        return {f.name: _plain(getattr(v, f.name)) for f in dataclasses.fields(v)}
    if isinstance(v, (frozenset, set)):
        return sorted(_plain(x) for x in v)
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    if isinstance(v, dict) or hasattr(v, "items"):
        return {str(k): _plain(x) for k, x in sorted(dict(v).items())}
    return v


def world_to_json(world: WorldState, policy: Optional[PlannerPolicy] = None) -> dict:
    return {"world": _plain(world), "policy": _plain(policy) if policy is not None else None}


def canonical(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()


def snapshot_hash(payload: dict) -> str:
    return "sha256:" + hashlib.sha256(canonical(payload)).hexdigest()


def world_from_json(payload: dict) -> Tuple[WorldState, Optional[PlannerPolicy]]:
    """The exact inverse of `world_to_json`: EVERY WorldState field comes back.

    2026-12-03, xc-tower-ubuntu: this read back eight fields and dropped the rest (host RAM
    pools and reserve, device leases, the ledger's held bytes, load times), so a plan that
    deferred flash_next on host RAM replayed as a grant, and 83 of 426 recorded plans
    "mismatched" when replayed on the very build that made them.
    `test_snapshots.test_every_world_field_survives_a_round_trip` fails when a field is
    added to WorldState without a way back here."""
    w = payload["world"]
    units = {}
    for kind, u in w["units"].items():
        units[kind] = Unit(**{**u, "residency": Residency(u["residency"]),
                              "servable_on": frozenset(u.get("servable_on") or ()),
                              "measured_on": frozenset(u.get("measured_on") or ()),
                              # JSON keys are strings; the planner looks the figure up by card
                              # COUNT (an int). Read back as "1", a measured 2.1 GB figure
                              # fell back to the 6.4 GB declaration, and a grant on 17 GB of
                              # measured free replayed as a defer (xc-tower 2026-12-04).
                              "footprint_by_cards": {int(k): v for k, v in
                                                     (u.get("footprint_by_cards") or {}).items()}})
    special = {
        "devices": lambda v: tuple(Device(**d) for d in v),
        "units": lambda v: units,
        "placements": lambda v: tuple(Placement(**{**p, "span": tuple(p.get("span") or ())}) for p in v),
        "requests": lambda v: tuple(Request(**r) for r in v),
    }
    kwargs = {}
    for f in dataclasses.fields(WorldState):
        if f.name in w:
            kwargs[f.name] = special.get(f.name, lambda v: v)(w[f.name])
    world = WorldState(**kwargs)
    pol = payload.get("policy")
    return world, (PlannerPolicy(**pol) if pol is not None else None)


def plan_signature(p: Plan) -> list:
    """What the ledger records per action, comparable across a replay: the
    decision, the unit, the device and (for Grant/Defer/Yield) the request."""
    out = []
    for a in p.actions:
        name = {Evict: "evict", Load: "load", Grant: "grant", Defer: "defer",
                Yield: "yield"}[type(a)]
        out.append((name, getattr(a, "kind", None), getattr(a, "device_id", None),
                    getattr(a, "request_id", None)))
    return sorted(out, key=lambda t: tuple(str(x) for x in t))


class SnapshotStore:
    PRUNE_EVERY_S = 60.0

    def __init__(self, root: str, *, max_bytes: int = 512 * 1024 * 1024,
                 max_age_s: Optional[float] = None,
                 max_files: int = 20000,
                 clock: Callable[[], float] = time.time,
                 log: Callable[[str], None] = lambda *_: None,
                 defer_plan_pruning: bool = False) -> None:
        self.root = root
        self.max_bytes = max_bytes
        self.max_age_s = max_age_s
        self.max_files = max_files
        self._clock = clock
        self._log = log
        self.failed = 0
        self.prune_failed = 0
        self._defer_plan_pruning = defer_plan_pruning
        self._pruned_at: Optional[float] = None
        # No directory or file operations under this lock. Only callers
        # touching the same snapshot serialize with its final removal.
        self._state = threading.Lock()
        self._paths = weakref.WeakValueDictionary()
        self._worker: Optional[threading.Thread] = None
        self._scan_complete = False
        self._dirty = False
        # Since the last completed scan. A stalled or failed worker cannot
        # grow the directory by more than one additional retention window.
        self._new_files = self._new_bytes = 0
        self._writing = self._writing_bytes = 0
        os.makedirs(root, exist_ok=True)

    def _path(self, h: str) -> str:
        return os.path.join(self.root, h.split(":", 1)[1] + ".json.gz")

    def _path_lock(self, path: str):
        with self._state:
            return self._paths.setdefault(path, threading.Lock())

    @staticmethod
    def _bytes(st) -> int:
        # A small compressed snapshot can occupy a whole filesystem block.
        return getattr(st, "st_blocks", 0) * 512 or st.st_size

    def _publish(self, tmp: str, path: str, deferred: bool) -> None:
        if not deferred:
            os.replace(tmp, path)
            return
        size = self._bytes(os.stat(tmp))
        with self._state:
            if (self._new_files + self._writing >= self.max_files or
                    self._new_bytes + self._writing_bytes + size > self.max_bytes):
                raise OSError("snapshot_retention_saturated")
            self._writing += 1
            self._writing_bytes += size
        written = False
        try:
            os.replace(tmp, path)
            written = True
        finally:
            with self._state:
                self._writing -= 1
                self._writing_bytes -= size
                if written:
                    self._new_files += 1
                    self._new_bytes += size
                    self._dirty = True

    def _store(self, payload: dict, deferred: bool) -> str:
        h = snapshot_hash(payload)
        path = self._path(h)
        with self._path_lock(path):
            try:
                info = os.stat(path, follow_symlinks=False)
            except FileNotFoundError:
                # Create exclusively on the same filesystem. Never truncate
                # an old staging name, a link or another writer's partial file.
                stage = tempfile.NamedTemporaryFile(dir=self.root, suffix=".tmp", delete=False)
                try:
                    with stage, gzip.GzipFile(filename="", fileobj=stage, mode="wb") as fh:
                        fh.write(canonical(payload))
                    self._publish(stage.name, path, deferred)
                except BaseException:
                    try:
                        os.unlink(stage.name)
                    except FileNotFoundError:
                        pass
                    raise
            else:
                if not stat.S_ISREG(info.st_mode):
                    raise OSError("snapshot_path_not_regular")
                os.utime(path, follow_symlinks=False)
                return h
        if not deferred:
            self._maybe_prune()
        return h

    def put(self, world: WorldState, policy: Optional[PlannerPolicy] = None) -> Optional[str]:
        """Publish evidence before the action row, even during a slow sweep."""
        try:
            return self._store(world_to_json(world, policy), self._defer_plan_pruning)
        except Exception as exc:
            self.failed += 1
            self._log(f"[snapshots] could not store plan state: {type(exc).__name__}: {exc}")
            return None
        finally:
            # Even a rejected write can restart maintenance after a fault.
            if self._defer_plan_pruning:
                self._request_prune()

    def put_payload(self, payload: dict) -> Optional[str]:
        """The standalone composition writer finishes its own retention."""
        try:
            return self._store(payload, False)
        except Exception as exc:
            self.failed += 1
            self._log(f"[snapshots] could not store decision input: {type(exc).__name__}: {exc}")
            return None

    def load_payload(self, h: str) -> dict:
        with gzip.open(self._path(h), "rb") as fh:
            return json.loads(fh.read())

    def load(self, h: str) -> Tuple[WorldState, Optional[PlannerPolicy]]:
        return world_from_json(self.load_payload(h))

    def _prune_error(self, exc: Exception) -> None:
        self.prune_failed += 1
        self._log(f"[snapshots] retention failed: {type(exc).__name__}: {exc}")

    def _request_prune(self) -> None:
        # One worker owns all sweeps. Never queue worlds, writes or hashes.
        try:
            with self._state:
                if self._worker is not None:
                    return
                # A hot, unchanged state needs no more scans after startup
                # unless a time limit applies or a failed scan left work.
                if (not self._dirty and self._scan_complete and
                        not self._new_files and self.max_age_s is None):
                    return
                self._dirty = True
                worker = threading.Thread(target=self._maintain, name="snapshot-retention", daemon=True)
                worker.start()
                self._worker = worker
        except Exception as exc:
            self._prune_error(exc)

    def _maintain(self) -> None:
        while True:
            with self._state:
                if not self._dirty:
                    self._worker = None
                    return
                last = self._pruned_at
            if last is not None:
                remaining = self.PRUNE_EVERY_S - (time.monotonic() - last)
                if remaining > 0:
                    time.sleep(remaining)
            with self._state:
                self._dirty = False
                self._scan_complete = False
                self._pruned_at = time.monotonic()
                files, size = self._new_files, self._new_bytes
            try:
                self._prune()
            except Exception as exc:
                self._prune_error(exc)
            else:
                # Only retire writes known to have preceded the scan.
                with self._state:
                    self._scan_complete = True
                    self._new_files -= files
                    self._new_bytes -= size

    def _maybe_prune(self) -> None:
        now = time.monotonic()
        if self._pruned_at is not None and now - self._pruned_at < self.PRUNE_EVERY_S:
            return
        self._pruned_at = now
        try:
            self._prune()
        except Exception as exc:
            self._prune_error(exc)

    def _prune(self) -> None:
        entries = []
        for name in os.listdir(self.root):
            if not name.endswith(".json.gz"):
                continue
            p = os.path.join(self.root, name)
            try:
                st = os.stat(p, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(st.st_mode):
                entries.append((st.st_mtime_ns, self._bytes(st), p, st.st_ino, st.st_ctime_ns))
        entries.sort()
        now = self._clock()
        total = sum(e[1] for e in entries)
        count = len(entries)
        for mtime, size, p, ino, ctime in entries:
            too_old = self.max_age_s is not None and now - mtime / 1e9 > self.max_age_s
            if not too_old and total <= self.max_bytes and count <= self.max_files:
                break
            with self._path_lock(p):
                try:
                    current = os.stat(p, follow_symlinks=False)
                    if (current.st_ino, current.st_mtime_ns, current.st_ctime_ns) != (ino, mtime, ctime):
                        continue
                    os.remove(p)
                except FileNotFoundError:
                    # A different maintenance owner already removed this file.
                    pass
            total -= size
            count -= 1


def snapshot_store_from_env(name: str, log: Callable[[str], None] = lambda *_: None
                            ) -> Optional[SnapshotStore]:
    """Follows the ledger's switches: off with `LIVESTACK_LEDGER=0`, the same
    age window (`LIVESTACK_LEDGER_AGE_DAYS`, unset = no age deletion) and its
    own byte cap (`LIVESTACK_SNAPSHOT_MAX_MB`, default 512) and file cap
    (`LIVESTACK_SNAPSHOT_MAX_FILES`, default 20000)."""
    if os.environ.get("LIVESTACK_LEDGER", "1") == "0":
        return None
    age = os.environ.get("LIVESTACK_LEDGER_AGE_DAYS", "").strip()
    root = os.path.join(os.path.expanduser("~"), ".cache", "livestack", "snapshots", name)
    return SnapshotStore(
        root,
        max_bytes=int(float(os.environ.get("LIVESTACK_SNAPSHOT_MAX_MB", "512")) * 1024 * 1024),
        max_age_s=float(age) * 86400 if age else None,
        max_files=int(os.environ.get("LIVESTACK_SNAPSHOT_MAX_FILES", "20000")),
        log=log,
        defer_plan_pruning=True,
    )
