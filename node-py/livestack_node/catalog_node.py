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
import urllib.request
from typing import Mapping, Optional, Tuple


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
    """A process-node config serving catalog ``row`` as ``kind`` with ``launch``."""
    ident = row.get("identity") or {}
    unit = {"kind": kind, "footprint": dict(row.get("footprint") or {}),
            "attributes": dict(ident.get("attributes") or {})}
    if ident.get("engine"):
        unit["engine"] = ident["engine"]
    if row.get("footprint_by_cards"):
        unit["footprint_by_cards"] = row["footprint_by_cards"]
    port = int(port or launch.get("port") or 0)
    cfg = {"host_id": host_id, "node_id": f"{host_id}:{port}", "kind": launch["kind"], "port": port,
           "worker_port": int(launch["worker_port"]), "argv": list(launch["argv"]),
           "cwd": launch.get("cwd"), "env": dict(launch.get("env") or {}), "units": [unit],
           "default_unit": kind, "broker_url": broker_url,
           "announce_url": f"http://{node_host}:{port}/livestack",
           "catalog_unit_id": row.get("unit_id")}
    for key in ("units_probe", "idle_seconds", "start_timeout", "proxy_timeout_s", "require_cgroup",
                "caller_token_file", "device_lease_owner"):
        if key in launch:
            cfg[key] = launch[key]
    return cfg


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("unit_id")
    ap.add_argument("--broker", default="http://127.0.0.1:8799")
    ap.add_argument("--host-id", required=True)
    ap.add_argument("--node-url-host", default=None, help="the address other hosts reach this node at")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    with urllib.request.urlopen(a.broker.rstrip("/") + "/harmony/units?scope=fleet", timeout=60) as r:
        rows = json.loads(r.read())["units"]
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
