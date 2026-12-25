"""snapshots.py — the exact state `plan()` decided on, stored so it can be re-run.

A ledger row for an eviction said what was evicted and why, and nothing about
the footprints, capacities or measured free memory the planner had in hand, so
nobody could re-run the decision to ask whether it was right.
`scheduler-policy-routine` design §10 names that as the blocker for tuning
placement at all. This stores the `WorldState` (and the `PlannerPolicy`) once
per distinct state, content-addressed, and every action row of that plan points
at it.

Bound (benchday rule 10): the store deletes oldest-first past a byte cap, and
past an age window when one is set, on every write. Identical states dedupe to
one file, so a 5-second reconcile loop that sees nothing change adds nothing.
Stdlib only (gzip), like the rest of the package.
"""
from __future__ import annotations

import dataclasses
import enum
import gzip
import hashlib
import json
import os
import time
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
    # The store is pruned at most this often, never on every write: a prune lists and
    # stats every file, and it runs inside the plan an /admit waits on. zz-joe
    # (2026-12-04): 345,971 snapshots after a month of uptime, under the byte cap
    # (small files), and every admit spent over two minutes in `_prune`.
    PRUNE_EVERY_S = 60.0

    def __init__(self, root: str, *, max_bytes: int = 512 * 1024 * 1024,
                 max_age_s: Optional[float] = None,
                 max_files: int = 20000,
                 clock: Callable[[], float] = time.time,
                 log: Callable[[str], None] = lambda *_: None) -> None:
        self.root = root
        self.max_bytes = max_bytes
        self.max_age_s = max_age_s
        # Bounded by count as well as bytes: the files are small, so a byte cap
        # alone let them pile up without limit (and slowed every prune).
        self.max_files = max_files
        self._pruned_at: Optional[float] = None
        self._clock = clock
        self._log = log
        self.failed = 0
        os.makedirs(root, exist_ok=True)

    def _path(self, h: str) -> str:
        return os.path.join(self.root, h.split(":", 1)[1] + ".json.gz")

    def put(self, world: WorldState, policy: Optional[PlannerPolicy] = None) -> Optional[str]:
        """Store (or re-touch) this state; return its hash, or None if it could
        not be written. A snapshot is evidence, never worth failing a plan for,
        but a failure is counted and logged rather than hidden."""
        try:
            payload = world_to_json(world, policy)
            h = snapshot_hash(payload)
            path = self._path(h)
            if os.path.exists(path):
                os.utime(path)          # age counts from last use, not first
                return h
            tmp = path + ".tmp"
            with gzip.open(tmp, "wb") as fh:
                fh.write(canonical(payload))
            os.replace(tmp, path)
            self._maybe_prune()
            return h
        except Exception as exc:
            self.failed += 1
            self._log(f"[snapshots] could not store plan state: {type(exc).__name__}: {exc}")
            return None

    def put_payload(self, payload: dict) -> Optional[str]:
        """Store any canonical-JSON input a decision was made on (a composition
        run stores the node facts it read). Same hash, dedupe and bound."""
        try:
            h = snapshot_hash(payload)
            path = self._path(h)
            if os.path.exists(path):
                os.utime(path)
                return h
            tmp = path + ".tmp"
            with gzip.open(tmp, "wb") as fh:
                fh.write(canonical(payload))
            os.replace(tmp, path)
            self._maybe_prune()
            return h
        except Exception as exc:
            self.failed += 1
            self._log(f"[snapshots] could not store decision input: {type(exc).__name__}: {exc}")
            return None

    def load_payload(self, h: str) -> dict:
        with gzip.open(self._path(h), "rb") as fh:
            return json.loads(fh.read())

    def load(self, h: str) -> Tuple[WorldState, Optional[PlannerPolicy]]:
        with gzip.open(self._path(h), "rb") as fh:
            return world_from_json(json.loads(fh.read()))

    def _maybe_prune(self) -> None:
        now = time.monotonic()
        if self._pruned_at is not None and now - self._pruned_at < self.PRUNE_EVERY_S:
            return
        self._pruned_at = now
        self._prune()

    def _prune(self) -> None:
        entries = []
        for name in os.listdir(self.root):
            if not name.endswith(".json.gz"):
                continue
            p = os.path.join(self.root, name)
            try:
                st = os.stat(p)
            except OSError:
                continue
            # What the file takes on disk (blocks), not its length: small files
            # cost a whole block each.
            entries.append((st.st_mtime, getattr(st, "st_blocks", 0) * 512 or st.st_size, p))
        entries.sort()
        now = self._clock()
        total = sum(e[1] for e in entries)
        count = len(entries)
        for mtime, size, p in entries:
            too_old = self.max_age_s is not None and now - mtime > self.max_age_s
            if not too_old and total <= self.max_bytes and count <= self.max_files:
                break
            try:
                os.remove(p)
                total -= size
                count -= 1
            except OSError:
                pass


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
    )
