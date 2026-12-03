"""The unit catalog: every unit the fleet serves, once, by what it IS (fleet placement,
increment 1; openspec harmony-fleet-units-measured-footprints-drain, capability
fleet-unit-placement).

READ-ONLY. Nothing here places, starts or loads anything. The catalog is built from what
nodes report (their units, attributes, engines, footprints), so that a later increment can
rank hosts for a unit and send a placement intent; until that ranker and its refusals
exist, no unit is placed on a host that does not already serve it.

A unit's id is the sha256 of its canonical identity: its attributes minus per-node capacity
and derived capabilities, plus its engine and engine revision. The same model served under
two names on two hosts is one catalog row; a different quantization or revision is another.

Each host broker keeps the catalog of its own host (`GET /harmony/units`), persisted so a
unit stays listed while its node is down (with when it was last seen); `?scope=fleet`
merges every linked host broker's catalog (`LIVESTACK_LINK_PEERS`).
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Dict, Iterable, Mapping, Optional

# Not part of what a unit IS: per-node capacity, capabilities derived from other attributes.
NOT_IDENTITY = frozenset({"max_concurrent", "thinking_off"})
MAX_ROWS = 512


def identity_of(unit) -> dict:
    """What a unit is, independent of the node serving it."""
    attrs = {k: v for k, v in dict(getattr(unit, "attributes", {}) or {}).items()
             if k not in NOT_IDENTITY}
    return {"attributes": attrs, "engine": str(getattr(unit, "engine", "") or ""),
            "engine_rev": str(getattr(unit, "engine_rev", "") or "")}


def unit_id(identity: Mapping) -> str:
    return hashlib.sha256(json.dumps(identity, sort_keys=True, default=str).encode()).hexdigest()[:16]


def default_path(host_id: str) -> Path:
    base = os.environ.get("LIVESTACK_LEDGER_DIR") or os.path.expanduser("~/.cache/livestack")
    return Path(base) / f"unit-catalog-{host_id}.json"


class UnitCatalog:
    def __init__(self, path: Optional[Path] = None, clock=time.time):
        self.path = Path(path) if path else None
        self._clock = clock
        self._lock = threading.Lock()
        self.rows: Dict[str, dict] = {}
        self._saved = ""
        if self.path:
            try:
                rows = json.loads(self.path.read_text())
                if isinstance(rows, dict):
                    self.rows = {k: v for k, v in rows.items() if isinstance(v, dict)}
            except (OSError, ValueError):
                self.rows = {}

    def observe(self, units: Iterable[tuple]) -> None:
        """Record units as nodes report them: ``(kind, unit, host_id, node[, launch])``
        tuples; ``launch`` is how that node starts its worker, when it says."""
        now = self._clock()
        with self._lock:
            for kind, unit, host_id, node, *more in units:
                launch = more[0] if more else None
                ident = identity_of(unit)
                if not ident["attributes"].get("class"):
                    continue                      # unlabelled: not a catalog entry
                uid = unit_id(ident)
                row = self.rows.setdefault(uid, {"unit_id": uid, "identity": ident,
                                                 "names": [], "served_by": {},
                                                 "first_seen": now})
                if kind not in row["names"]:
                    row["names"] = sorted(set(row["names"]) | {kind})
                fp = {k: float(v) for k, v in dict(getattr(unit, "footprint", {}) or {}).items()}
                prior = row.get("footprint") or {}
                # The largest figure any node has reported: a prior for a host that has
                # never run it (measured figures per layout ride along).
                row["footprint"] = {k: max(fp.get(k, 0.0), float(prior.get(k, 0.0)))
                                    for k in set(fp) | set(prior)}
                row["footprint_source"] = getattr(unit, "footprint_source", "") or ""
                by = {str(k): dict(v) for k, v in
                      dict(getattr(unit, "footprint_by_cards", {}) or {}).items()}
                if by:
                    row["footprint_by_cards"] = {**row.get("footprint_by_cards", {}), **by}
                row["max_devices"] = int(getattr(unit, "max_devices", 1) or 1)
                row["served_by"][f"{host_id}|{node}"] = {"host": host_id, "node": node,
                                                         "kind": kind, "last_seen": now,
                                                         **({"launch": launch} if launch else {})}
                row["last_seen"] = now
            if len(self.rows) > MAX_ROWS:            # bounded: drop the longest unseen
                for uid in sorted(self.rows, key=lambda u: self.rows[u].get("last_seen", 0))[
                        :len(self.rows) - MAX_ROWS]:
                    del self.rows[uid]
            self._save()

    def _save(self) -> None:
        if not self.path:
            return
        text = json.dumps(self.rows, sort_keys=True)
        # Rewritten only when a fact other than a last-seen time changed.
        shape = json.dumps({u: {k: v for k, v in r.items() if k not in ("last_seen", "served_by")}
                            | {"served_by": sorted((k, json.dumps(v.get("launch"), sort_keys=True))
                                                   for k, v in r.get("served_by", {}).items())}
                            for u, r in self.rows.items()}, sort_keys=True)
        if shape == self._saved and self.path.exists():
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(text)
            os.replace(tmp, self.path)
            self._saved = shape
        except OSError:
            pass

    def view(self) -> list:
        with self._lock:
            return sorted((dict(r) for r in self.rows.values()),
                          key=lambda r: (r["identity"]["attributes"].get("class", ""), r["unit_id"]))


def merge(catalogs: Iterable[list]) -> list:
    """One fleet catalog from several hosts' catalogs: same unit id, one row."""
    out: Dict[str, dict] = {}
    for rows in catalogs:
        for r in rows or []:
            uid = r.get("unit_id")
            if not uid:
                continue
            cur = out.get(uid)
            if cur is None:
                out[uid] = json.loads(json.dumps(r))
                continue
            cur["names"] = sorted(set(cur.get("names", [])) | set(r.get("names", [])))
            cur["served_by"] = {**cur.get("served_by", {}), **r.get("served_by", {})}
            fp, other = cur.get("footprint", {}), r.get("footprint", {})
            cur["footprint"] = {k: max(float(fp.get(k, 0)), float(other.get(k, 0)))
                                for k in set(fp) | set(other)}
            cur["last_seen"] = max(cur.get("last_seen", 0), r.get("last_seen", 0))
    return sorted(out.values(), key=lambda r: (r["identity"]["attributes"].get("class", ""),
                                               r["unit_id"]))
