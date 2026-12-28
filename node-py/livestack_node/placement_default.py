"""placement_default.py — the fleet problem builder and `default-v1`.

`problem_from_fleet` is the HARD-CONSTRAINT stage: it asks `fleet_rank.rank` which
candidates are eligible at all (serves the kind, in region policy, meets the
requirement, fresh, not leased, not held back as cold) and stamps the answer on
each candidate with the rule that decided it. `default_v1` is the SOFT stage: the
existing `fleet_rank` ordering (readiness, region / measured distance, load,
preference such as native streaming, ties on target id), unchanged, behind the
`placement/v1` interface. fleet_rank.py is not rewritten; it IS the default.

A candidate's `facts` carry the node row under `fleet.node`, so the logged problem
is enough to replay the default offline. `context` carries the vantage, the
region policy and the link table slice distance needs (`fleet.hosts`), under
namespaced keys.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from . import placement
from .fleet_rank import _serves, rank


def _target_id(node: dict) -> str:
    peer = node.get("peer", "")
    return peer[: -len("/livestack")] if peer.endswith("/livestack") else peer


def _view_without(view: dict, exclude) -> dict:
    if not exclude:
        return view
    drop = {e.rstrip("/") for e in exclude}
    return {**view, "hosts": {
        hid: {**h, "nodes": [n for n in h.get("nodes") or []
                             if str(n.get("peer") or "").rsplit("/livestack", 1)[0].rstrip("/") not in drop]}
        for hid, h in (view.get("hosts") or {}).items()}}


def problem_from_fleet(view: dict, kind: str, *, vantage: str, require: Optional[dict],
                       prefer: list, regions: Optional[List[str]], expected_tokens: Optional[int],
                       exclude=(), now: Optional[float] = None,
                       max_wait_s: Optional[float] = None,
                       single_classifier: bool = False, bounded_generation: bool = False) -> "tuple[dict, dict]":
    """(problem, rank_result). `rank_result` is fleet_rank's own answer, returned
    so a caller can keep its explanatory record exactly as it was."""
    view = _view_without(view, exclude)
    result = rank(view, kind, vantage=vantage, require=require, prefer=prefer, now=now,
                  expected_tokens=expected_tokens, allow_regions=regions, max_wait_s=max_wait_s,
                  single_classifier=single_classifier, bounded_generation=bounded_generation)
    nodes = {}
    for hid, h in (view.get("hosts") or {}).items():
        for n in h.get("nodes") or []:
            nodes[_target_id(n)] = (hid, n)
    cands = []
    devices = set()
    for c in result["candidates"]:
        # A node that does not host the kind is not a candidate for it; carrying
        # every such node made a speech problem ~55 KB and the log's retention short.
        if c.reason.startswith("filtered: does not host"):
            continue
        hid, node = nodes.get(c.target_id, (c.host_id, {}))
        eligible = c.outcome != "filtered"
        if node.get("device_id"):
            devices.add((hid, node["device_id"]))
        cands.append({
            "id": c.target_id, "eligible": eligible,
            **({} if eligible else {"ineligible_reason": c.reason}),
            "facts": {"fleet.host_id": hid, "fleet.node": node, "ready": c.ready,
                      "region": c.region, "distance_ms": c.distance_ms,
                      "distance_band": c.distance_band, "load": c.load,
                      "inventory": c.inventory},
        })
    hosts = {hid: {"links": h.get("links") or {},
                   "region": next(((n.get("region") or "").strip().lower() or None
                                   for n in h.get("nodes") or [] if n.get("region")), None),
                   **_residents(h, {d for x, d in devices if x == hid}, kind)}
             for hid, h in (view.get("hosts") or {}).items()}
    problem = placement.make_problem(
        kind, {"require": require or {}, "prefer": prefer or [], "regions": list(regions or []),
               "expected_tokens": expected_tokens,
               **({"single_classifier": True} if single_classifier is True else {}),
               **({"bounded_generation": True} if bounded_generation is True else {}),
               **({"max_wait_s": max_wait_s} if max_wait_s is not None else {})},
        cands,
        {"fleet.vantage": vantage, "fleet.hosts": hosts, "fleet.relays": view.get("relays") or {},
         "fleet.generated_at": view.get("generated_at")},
        now=result["generated_at"])  # Reuse the observation boundary for replay.
    return problem, result


def _residents(host: dict, devices: set, kind: str) -> dict:
    """The co-tenants a candidate's device could evict, as the fit rule reads them.

    A node that does not host the kind is dropped from the problem, but its
    resident units still share a candidate's device: `fleet_rank.cannot_fit`
    counts an idle, lower-priority resident as room the planner would free.
    Without them the re-rank saw a device holding an idle LLM as full and
    dropped a candidate the problem had stamped eligible (2026-12-13, zz-leaky:
    free 4.4 GB + evictable 0.0 GB < 4.7 GB for asr, with a 28 GB idle LLM at
    priority 110 beside it). Only devices that carry a candidate, and only
    resident units, so the problem stays small.
    """
    rows = []
    for n in host.get("nodes") or []:
        if not devices or n.get("device_id") not in devices or _serves(n, kind):
            continue
        units = [{**{k: u[k] for k in ("kind", "priority", "resident", "busy", "footprint") if k in u},
                  **({"reload_s": back} if (back := _reload_s(n, u)) is not None else {})}
                 for u in n.get("units") or [] if isinstance(u, dict) and u.get("resident")]
        if units:
            # The cold classifier comparison ignores stale tenants. Compact
            # records historically omitted the membership state for fresh rows.
            rows.append({"device_id": n["device_id"], "units": units,
                         **({"state": n["state"]} if "state" in n and n["state"] != "fresh" else {})})
    return {"residents": rows} if rows else {}


def _reload_s(node: dict, unit: dict) -> Optional[float]:
    """What loading this unit again was measured to cost, or None when never measured."""
    kind = unit.get("kind")
    cold = ((node.get("load") or {}).get("cold_start_s") or {}).get(kind)
    per_unit = ((node.get("inventory") or {}).get("units") or {}).get(kind) or {}
    for row in (cold, (per_unit.get("llm") or {}).get("load_s")):
        value = row.get("value") if isinstance(row, dict) else row
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            return float(value)
    return None


def _rebuild_view(problem: dict) -> dict:
    ctx = problem.get("context") or {}
    hosts: Dict[str, dict] = {}
    residents: Dict[str, list] = {}
    for hid, meta in (ctx.get("fleet.hosts") or {}).items():
        stub = [{"region": meta["region"]}] if meta.get("region") else []
        hosts[hid] = {"links": meta.get("links") or {}, "nodes": stub}
        # Peerless rows: fleet_rank filters them as "does not host" and reads
        # their units only to count what a candidate's device could evict.
        residents[hid] = [{"region": meta.get("region"), **r} for r in meta.get("residents") or []]
    for c in problem.get("candidates") or []:
        f = c.get("facts") or {}
        hid = f.get("fleet.host_id")
        node = f.get("fleet.node")
        if hid is None or not node:
            continue
        hosts.setdefault(hid, {"links": {}, "nodes": []})
        hosts[hid]["nodes"] = [n for n in hosts[hid]["nodes"] if n.get("peer")] + [node]
    for hid, rows in residents.items():
        hosts[hid]["nodes"] += rows
    return {"generated_at": ctx.get("fleet.generated_at"), "hosts": hosts,
            "relays": ctx.get("fleet.relays") or {}}


def default_v1(problem: dict) -> dict:
    """The deterministic default. Unknown facts and context keys are ignored."""
    req = problem.get("request") or {}
    result = rank(_rebuild_view(problem), problem["kind"],
                  vantage=(problem.get("context") or {}).get("fleet.vantage") or "direct",
                  require=req.get("require") or None, prefer=req.get("prefer") or [],
                  now=problem.get("ts"), expected_tokens=req.get("expected_tokens"),
                  allow_regions=req.get("regions") or None, max_wait_s=req.get("max_wait_s"),
                  single_classifier=req.get("single_classifier") is True,
                  bounded_generation=req.get("bounded_generation") is True)
    allowed = set(placement.eligible_ids(problem))
    rows = []
    for t in result["targets"]:
        if t["target_id"] in allowed:
            rows.append({"id": t["target_id"], "score": -float(t["rank"]),
                         "explain": {"rank": t["rank"], "reason": t["reason"],
                                     "distance_band": t.get("distance_band"),
                                     "distance_ms": t.get("distance_ms"),
                                     "load": t.get("load"), "preferences": t.get("preferences"),
                                     "finish_s": t.get("finish_s"),
                                     **{k: t[k] for k in ("classifier_samples", "estimated_service_s",
                                                           "classifier_overlap_s", "generation_samples") if k in t}}})
    return {"ranking": rows}


placement.register(placement.DEFAULT_RANKER, default_v1, trusted=True)

from . import placement_cost  # noqa: E402,F401 - registers `waiting-cost@1`
