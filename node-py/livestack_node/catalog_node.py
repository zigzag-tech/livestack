"""A process node generated from a unit catalog row (openspec 3.5).

    python -m livestack_node.catalog_node <unit_id> --broker http://127.0.0.1:8799 \\
        --host-id <this host> --out <config.json> [--node-url-host <mesh ip>] [--port N]

The catalog row says what the unit IS (its identity and attributes), how much it holds
(the largest footprint any node reported, per card layout where measured), and, for each
node serving it, how that node starts its worker (`launch`, reported by process nodes).
This writes a process-node config for this host from it: the unit row as the catalog knows
it, the launch recipe of a node on this host if there is one, otherwise of any node whose
recipe names paths that exist here. A recipe whose interpreter or working directory is not
on this host is refused with the paths it needs: install the engine (and fetch the weights,
`POST /harmony/units/<id>/fetch`) first. Nothing is started; the config is for a service.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from typing import Dict, Mapping, Optional, Tuple


def pick_launch(row: Mapping, host_id: str, exists=os.path.exists) -> Tuple[Optional[dict], Optional[str], str]:
    """(launch recipe, the kind it serves the unit as, why not) for this host."""
    entries = [v for v in (row.get("served_by") or {}).values() if v.get("launch")]
    if not entries:
        return None, None, "no node serving this unit reports how it starts its worker"
    entries.sort(key=lambda v: (v.get("host") != host_id, -float(v.get("last_seen") or 0)))
    missing = []
    for v in entries:
        launch = v["launch"]
        need = [p for p in ([(launch.get("argv") or [None])[0], launch.get("cwd")]) if p]
        absent = [p for p in need if not exists(p)]
        if not absent:
            return launch, v.get("kind"), ""
        missing.append(f"{v.get('host')}: {', '.join(absent)}")
    return None, None, "no recipe's paths exist on this host (" + "; ".join(missing) + ")"


def config_for(row: Mapping, host_id: str, launch: Mapping, kind: str, *, node_host: str,
               port: Optional[int] = None, broker_url: str = "http://127.0.0.1:8799") -> dict:
    """A process-node config for ``host_id`` from a node's launch recipe (its whole config
    minus identity). On another host the announce address is that host's."""
    port = int(port or launch.get("port_hint") or launch.get("port") or 0)
    cfg = {k: v for k, v in launch.items() if k not in ("port_hint", "host_id_hint", "node_id_hint")}
    cfg.update(host_id=host_id, node_id=f"{host_id}:{port}", port=port)
    if cfg.get("announce_url"):
        cfg["announce_url"] = f"http://{node_host}:{port}/livestack"
    if not cfg.get("units"):
        ident = row.get("identity") or {}
        cfg["units"] = [{"kind": kind, "footprint": dict(row.get("footprint") or {}),
                         "attributes": dict(ident.get("attributes") or {})}]
        cfg.setdefault("default_unit", kind)
    return cfg


def host_files(rows, host_id: str) -> Dict[str, object]:
    """Every unit file of ``host_id`` regenerated from the catalog: one process-node config
    per node (named for its port), and ``llm-units.json`` from a harmony-llm node's rows."""
    # One node per port: a node reached under two addresses (its mesh URL and a localhost
    # seed) is listed twice, and the alias can carry an older recipe; the most recently
    # seen entry is the node as it runs now.
    #
    # A DECLARED recipe wins over what the node reports: the declaration is the change, the
    # report is what still runs until the file is regenerated. Before, the running node's
    # report (refreshed every few seconds) always won, so re-declaring a facade (xc-tower's
    # drama3 on both cards, 2026-12-04) regenerated its old file.
    by_port: Dict[int, tuple] = {}
    for r in rows:
        for v in (r.get("served_by") or {}).values():
            launch = v.get("declared_launch") or v.get("launch")
            if v.get("host") == host_id and launch:
                port = urllib.parse.urlparse(str(v.get("node"))).port
                rank = (1 if v.get("declared_launch") else 0,
                        float(v.get("declared_at") or v.get("last_seen") or 0))
                if port and (port not in by_port or rank > by_port[port][0]):
                    by_port[port] = (rank, str(v.get("node")), launch)
    out: Dict[str, object] = {}
    for port, (_, url, launch) in sorted(by_port.items()):
        if launch.get("kind") == "harmony-llm":
            # One harmony-llm node per card: a node on any port but harmony-llm's default
            # (8188) gets its own file (xc-tower-ubuntu 2026-12-04, flash_next offered on GPU0 too).
            name = "llm-units.json" if port == 8188 else f"llm-units-{port}.json"
            out[name] = launch.get("units") or []
        elif launch.get("argv") and launch.get("worker_port") is not None:
            cfg = config_for({}, host_id, launch, launch.get("default_unit") or "",
                             node_host=urllib.parse.urlparse(url).hostname, port=port)
            # The same host: the node keeps the name it gave itself, and its own node id.
            own = launch.get("host_id_hint") or host_id
            cfg.update(host_id=own, node_id=launch.get("node_id_hint") or f"{own}:{port}")
            out[f"node-{port}.json"] = cfg
    _refuse_conflicting_exclusivity(out)
    return out


class CatalogConflict(ValueError):
    """The catalog declares one unit two incompatible ways on one host."""


def _refuse_conflicting_exclusivity(files: Mapping[str, object]) -> None:
    """A unit served by two nodes of one host must declare `exclusive_device` the same way on
    both. The host broker folds the nodes' copies of a unit into one and a whole-device claim
    wins (hostbroker `merge`), so one stale copy makes the unit exclusive on every card: on
    xc-tower-ubuntu (2026-12-04) flash_next was fixed on GPU0's node but still exclusive in
    GPU1's file, and a small load evicted it from GPU0. Generation fails, naming both files."""
    seen: Dict[str, Dict[bool, list]] = {}
    for name, content in files.items():
        units = content if isinstance(content, list) else (content or {}).get("units") or []
        for u in units:
            if not isinstance(u, dict):
                continue
            kind = u.get("name") or u.get("kind")
            if kind:
                seen.setdefault(kind, {}).setdefault(bool(u.get("exclusive_device")), []).append(name)
    clashes = [f"{kind}: exclusive_device true in {', '.join(v[True])}, false in {', '.join(v[False])}"
               for kind, v in sorted(seen.items()) if len(v) == 2]
    if clashes:
        raise CatalogConflict("units declared with conflicting exclusive_device on one host "
                              "(the broker would make them exclusive everywhere): "
                              + "; ".join(clashes))


def compare(generated: Mapping[str, object], current: Mapping[str, object]) -> list:
    """Differences between generated files and the files in place, by name and key."""
    diffs = []
    for name, want in generated.items():
        have = current.get(name)
        if name.startswith("node-") and isinstance(have, list):   # candidates for one port
            have = min(have, key=lambda c: sum(1 for k in set(want) | set(c)
                                                 if want.get(k) != c.get(k))) if have else None
        if have is None:
            diffs.append(f"{name}: no file in place to compare")
        elif have != want:
            keys = (sorted(set(want) | set(have)) if isinstance(want, dict) and isinstance(have, dict)
                    else ["(content)"])
            changed = [k for k in keys if not isinstance(want, dict) or want.get(k) != have.get(k)]
            diffs.append(f"{name}: differs in {changed}")
    return diffs


def current_files(config_dir: str, llm_units: Optional[str] = None) -> Dict[str, object]:
    """The unit files in place, named as `host_files` names them (process-node configs by
    port, harmony-llm's unit file as llm-units.json)."""
    out: Dict[str, object] = {}
    for name in sorted(os.listdir(config_dir)):
        if not name.endswith(".json"):
            continue
        try:
            cfg = json.load(open(os.path.join(config_dir, name)))
        except (OSError, ValueError):
            continue
        if isinstance(cfg, dict) and cfg.get("port") and cfg.get("argv") and "units" in cfg:
            # Several files may name one port (retired configs kept beside live ones); all
            # are candidates and `compare` takes the one that matches best.
            out.setdefault(f"node-{cfg['port']}.json", []).append(cfg)
    if llm_units and os.path.exists(llm_units):
        out["llm-units.json"] = json.load(open(llm_units))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("unit_id", nargs="?")
    ap.add_argument("--broker", default="http://127.0.0.1:8799")
    ap.add_argument("--host-id", required=True)
    ap.add_argument("--node-url-host", default=None, help="the address other hosts reach this node at")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--out", help="a config file (one unit) or, with --host-files, a directory")
    ap.add_argument("--host-files", action="store_true",
                    help="every unit file of --host-id, regenerated from the catalog")
    ap.add_argument("--check", metavar="CONFIG_DIR",
                    help="with --host-files: compare with the process-node configs in place")
    ap.add_argument("--llm-units", default="/etc/harmony/llm-units.json")
    a = ap.parse_args(argv)
    with urllib.request.urlopen(a.broker.rstrip("/") + "/harmony/units?scope=fleet", timeout=60) as r:
        rows = json.loads(r.read())["units"]
    if a.host_files:
        try:
            files = host_files(rows, a.host_id)
        except CatalogConflict as e:
            print(f"catalog_node: {e}", file=sys.stderr)
            return 2
        if a.check:
            diffs = compare(files, current_files(a.check, a.llm_units))
            for d in diffs:
                print(f"catalog_node: {d}")
            print(f"catalog_node: {len(files)} file(s) generated, {len(diffs)} differ")
            return 0 if not diffs else 1
        if not a.out:
            print("catalog_node: --out DIR is required to write", file=sys.stderr)
            return 2
        os.makedirs(a.out, exist_ok=True)
        for name, content in files.items():
            with open(os.path.join(a.out, name), "w") as fh:
                json.dump(content, fh, indent=2)
        print(f"catalog_node: wrote {len(files)} file(s) to {a.out}")
        return 0
    if not a.unit_id or not a.out:
        print("catalog_node: a unit id and --out are required", file=sys.stderr)
        return 2
    row = next((r for r in rows if r["unit_id"] == a.unit_id), None)
    if row is None:
        print(f"catalog_node: no catalog unit {a.unit_id}", file=sys.stderr)
        return 2
    launch, kind, why = pick_launch(row, a.host_id)
    if launch is None:
        print(f"catalog_node: cannot run {row['names']} here: {why}", file=sys.stderr)
        return 3
    cfg = config_for(row, a.host_id, launch, kind, node_host=a.node_url_host or a.host_id,
                     port=a.port, broker_url=a.broker)
    with open(a.out, "w") as fh:
        json.dump(cfg, fh, indent=2)
    print(f"catalog_node: wrote {a.out} for {kind} ({row['unit_id']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
