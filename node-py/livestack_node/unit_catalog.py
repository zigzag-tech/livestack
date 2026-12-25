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
merges every linked host broker's catalog (`LIVESTACK_LINK_PEERS`). Units can also be
DECLARED (`POST /harmony/units`, `UnitCatalog.declare`), on a host broker or the fleet
broker, before any node serves them; `python -m livestack_node.unit_catalog --import`
declares the units of existing process-node config files.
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
                prev = row["served_by"].get(f"{host_id}|{node}") or {}
                # A node that reports no recipe keeps the one declared for it (harmony-llm's
                # unit file, imported with --import-llm-units).
                kept = {} if launch else {k: prev[k] for k in ("launch", "declared") if k in prev}
                # A declared recipe outlives the node's own reports: it is what the unit file
                # is generated from (see catalog_node.host_files).
                kept.update({k: prev[k] for k in ("declared_launch", "declared_at") if k in prev})
                row["served_by"][f"{host_id}|{node}"] = {"host": host_id, "node": node,
                                                         "kind": kind, "last_seen": now,
                                                         **kept, **({"launch": launch} if launch else {})}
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

    def declare(self, decl: Mapping, by: str = "") -> dict:
        """Declare a unit once (openspec 3.1): what it IS (``attributes`` with a ``class``,
        ``engine``, ``engine_rev``), the ``names`` it is asked for by, and optionally a
        footprint prior, a launch recipe (how a process node starts its worker) and host
        requirements. A unit nodes already serve gets the declaration merged in; a declared
        unit no node serves yet is listed with ``served_by`` empty, for placement and
        catalog_node to start one from it."""
        attrs = {k: v for k, v in dict(decl.get("attributes") or {}).items() if k not in NOT_IDENTITY}
        if not attrs.get("class"):
            raise ValueError("a declared unit needs attributes.class")
        names = sorted({str(n) for n in decl.get("names") or [] if n})
        if not names:
            raise ValueError("a declared unit needs at least one name")
        ident = {"attributes": attrs, "engine": str(decl.get("engine") or ""),
                 "engine_rev": str(decl.get("engine_rev") or "")}
        uid = unit_id(ident)
        now = self._clock()
        with self._lock:
            row = self.rows.setdefault(uid, {"unit_id": uid, "identity": ident, "names": [],
                                             "served_by": {}, "first_seen": now})
            row["names"] = sorted(set(row["names"]) | set(names))
            fp = {k: float(v) for k, v in dict(decl.get("footprint") or {}).items()}
            if fp:
                prior = row.get("footprint") or {}
                row["footprint"] = {k: max(fp.get(k, 0.0), float(prior.get(k, 0.0)))
                                    for k in set(fp) | set(prior)}
                row.setdefault("footprint_source", "declared")
            if decl.get("max_devices"):
                row["max_devices"] = int(decl["max_devices"])
            row["declared"] = {"at": now, "by": by,
                               **{k: decl[k] for k in ("launch", "requires_host") if decl.get(k)}}
            if decl.get("host") and decl.get("node") and decl.get("launch"):
                # Declared as served by a node on a host, with how that node runs: the record a
                # host's unit file is generated from (catalog_node --host-files).
                key = f"{decl['host']}|{decl['node']}"
                cur = row["served_by"].get(key) or {"host": decl["host"], "node": decl["node"],
                                                   "kind": names[0]}
                cur.update(launch=decl["launch"], declared=True, declared_launch=decl["launch"],
                           declared_at=now, last_seen=max(float(cur.get("last_seen") or 0), now))
                row["served_by"][key] = cur
            row.setdefault("last_seen", now)
            self._save()
            return dict(row)

    def retire(self, uid: str) -> bool:
        """Remove a unit from the catalog: no placement ranks it and no unit file is generated
        from it. A node that still serves it lists it again on its next report, so stop the
        node first. False when the catalog has no such unit."""
        with self._lock:
            if self.rows.pop(uid, None) is None:
                return False
            self._save()
            return True

    def retire_node(self, uid: str, node: str) -> bool:
        """Remove one node from a unit's row; the nodes that are left keep serving it. Stop
        the node first (it lists itself again on its next report). False when the unit is
        not listed as served by that node."""
        with self._lock:
            row = self.rows.get(uid)
            gone = [k for k, v in (row or {}).get("served_by", {}).items() if v.get("node") == node]
            if not gone:
                return False
            recipes = [row["served_by"].pop(k).get("declared_launch") for k in gone]
            left = [v for v in row["served_by"].values() if v.get("declared_launch")]
            if left and (row.get("declared") or {}).get("launch") in recipes:
                # The row's own recipe was the removed node's: keep the latest one still declared.
                last = max(left, key=lambda v: v.get("declared_at", 0))
                row["declared"].update(launch=last["declared_launch"], at=last.get("declared_at"))
            self._save()
            return True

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


def declaration_from_config(cfg: Mapping) -> list:
    """Declarations for the units of a process-node config file (its rows and launch)."""
    from .process_node import launch_recipe
    out = []
    for row in cfg.get("units") or []:
        attrs = dict(row.get("attributes") or {})
        if not attrs.get("class"):
            continue
        out.append({"names": [row["kind"]], "attributes": attrs, "engine": row.get("engine") or "",
                    "engine_rev": row.get("engine_rev") or "",
                    "footprint": dict(row.get("footprint") or {}) if isinstance(row.get("footprint"), dict)
                    else {"vram_bytes": float(row.get("footprint") or 0)},
                    "max_devices": row.get("max_devices"), "launch": launch_recipe(cfg)})
    return out


def declarations_from_llm_units(rows: list, host: str, node: str) -> list:
    """Declarations for a harmony-llm unit file: every unit, served by ``node`` on ``host``,
    with the whole file as that node's launch recipe (so the file can be regenerated)."""
    launch = {"kind": "harmony-llm", "units": rows}
    return [{"names": [r["name"]], "attributes": dict(r.get("attributes") or {}),
             "engine": r.get("engine") or "vllm", "engine_rev": r.get("engine_rev") or "",
             "footprint": {"vram_bytes": float(r.get("footprint_gb") or 0) * (1 << 30),
                           **({"ram_bytes": float(r["ram_gb"]) * (1 << 30)} if r.get("ram_gb") else {})},
             "host": host, "node": node, "launch": launch}
            for r in rows if (r.get("attributes") or {}).get("class")]


def main(argv=None) -> int:
    """python -m livestack_node.unit_catalog --import <config.json>... --broker URL
    python -m livestack_node.unit_catalog --import-llm-units <file> --host H --node URL --broker URL"""
    import argparse
    import urllib.request
    ap = argparse.ArgumentParser(description="Declare the units of process-node config files.")
    ap.add_argument("--import", dest="files", nargs="+", default=[])
    ap.add_argument("--import-llm-units", default=None)
    ap.add_argument("--host", default=None)
    ap.add_argument("--node", default=None, help="the harmony-llm node's URL (…/livestack)")
    ap.add_argument("--node-host", default=None,
                    help="with --import and --host: the address other hosts reach these nodes at; "
                         "each config is then declared as served by http://<node-host>:<port>/livestack "
                         "on --host, so catalog_node --host-files generates its unit file")
    ap.add_argument("--broker", default="http://127.0.0.1:8799")
    a = ap.parse_args(argv)
    n = 0
    decls = []
    for f in a.files:
        cfg = json.loads(Path(f).read_text())
        for d in declaration_from_config(cfg):
            # Node-bound, like --import-llm-units: a facade that is not running (xc-tower-ubuntu's
            # stopped user units, 2026-12-04) has no live recipe in the catalog, so without the
            # binding --host-files had nothing to generate it from.
            if a.host and a.node_host and cfg.get("port"):
                d = {**d, "host": a.host, "node": f"http://{a.node_host}:{int(cfg['port'])}/livestack"}
            decls.append((f, d))
    if a.import_llm_units:
        if not (a.host and a.node):
            raise SystemExit("--import-llm-units needs --host and --node")
        decls += [(a.import_llm_units, d) for d in declarations_from_llm_units(
            json.loads(Path(a.import_llm_units).read_text()), a.host, a.node)]
    for f, decl in decls:
        req = urllib.request.Request(a.broker.rstrip("/") + "/harmony/units",
                                     data=json.dumps(decl).encode(),
                                     headers={"content-type": "application/json"}, method="POST")
        row = json.loads(urllib.request.urlopen(req, timeout=30).read())
        print(f"{f}: {decl['names']} -> {row['unit_id']}")
        n += 1
    print(f"declared {n} unit(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
