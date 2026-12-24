"""placement_cost.py — `waiting-cost@1`: the candidate that costs people the least waiting.

Openspec `harmony-learns-who-is-waiting`. One number per candidate, in seconds:

    cost = urgency x (round trips + expected load) + harm

* **expected load**: a cold unit's measured cold start. For a unit the view calls resident,
  the same figure times the chance that it has unloaded since the view was read (2026-12-20:
  a "loaded" engine 955 ms away had just unloaded, and a 2 s clip took 45 s).
* **harm**: when the unit does not fit beside what is resident, the reload each displaced
  unit's next caller pays. No forecast of that next caller exists here yet, so it is
  taken as certain.

It is run in SHADOW (`HARMONY_PLACEMENT_SHADOW`): its answer is logged and never acted on.
A candidate whose price needs a figure nobody measured is UNPRICED: it keeps the default's
order, behind the priced ones, and is named. If the default's first choice is itself
unpriced there is nothing to compare, and the default stands. Otherwise another candidate
must win by a clear margin, so two near-equal prices do not make traffic swing.

No unit, kind or class is named: what differs between them is measured or stated.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from . import placement
from .fleet_rank import warm_for

NAME = "waiting-cost@1"
# Connect, open the session, final answer: round trips a caller waits for.
ROUND_TRIPS = 3
# An idle worker may be stopped this long after its last use (`idle_seconds`), so a view this
# old says nothing about whether one is still loaded.
IDLE_FLOOR_S = 60.0
MARGIN_S, MARGIN_SHARE = 0.5, 0.2
# A second of the caller's time against a second of a displaced unit's next caller.
URGENCY = {"interactive": 1.0, "normal": 0.2, "background": 0.04}
HELD_BACK = "filtered: not ready"          # cold, held back only because something is warm


def _number(value: Any) -> Optional[float]:
    if isinstance(value, dict):
        value = value.get("value", value.get("vram_bytes"))
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _serving_unit(node: dict, kind: str) -> Optional[dict]:
    """The unit the node would load for `kind`: as `fleet_rank._room`, its most important one."""
    units = [u for u in node.get("units") or [] if isinstance(u, dict)]
    named = [u for u in units if u.get("kind") == kind
             or (u.get("attributes") or {}).get("class") == kind] or units
    return min(named, key=lambda u: u.get("priority", 100)) if named else None


def _displaced(problem: dict, host_id: str, node: dict, need: float, free: float, prio: float) -> List[dict]:
    """The idle, less important residents that would leave, least important first."""
    hosts = (problem.get("context") or {}).get("fleet.hosts") or {}
    rows = [r for r in (hosts.get(host_id) or {}).get("residents") or []
            if r.get("device_id") == node.get("device_id")]
    idle = sorted((u for r in rows for u in r.get("units") or []
                   if not u.get("busy") and u.get("priority", 100) > prio),
                  key=lambda u: -u.get("priority", 100))
    out = []
    for u in idle:
        if free >= need:
            break
        out.append(u)
        free += _number(u.get("footprint")) or 0.0
    return out


def price(problem: dict, candidate: dict) -> Dict[str, Any]:
    """{cost_s, ...its terms} or {unpriced: why}."""
    facts = candidate.get("facts") or {}
    node = facts.get("fleet.node") or {}
    kind, req = problem.get("kind", ""), problem.get("request") or {}
    # Link-matrix ms preferred; when that host pair was never measured use the
    # broker's measured probe_ms to the node rather than leaving a reachable node
    # unpriced (both are real measurements, never a guessed 0).
    distance = _number(facts.get("distance_ms"))
    if distance is None:
        distance = _number(node.get("probe_ms"))
    if distance is None:
        return {"unpriced": "distance never measured"}
    unit = _serving_unit(node, kind)
    if unit is None:
        return {"unpriced": "no unit declared"}
    warm = bool(unit.get("resident")) and warm_for(node, kind, req.get("require") or None) is not False
    load = _number(((node.get("load") or {}).get("cold_start_s") or {}).get(unit.get("kind")))
    if load is None:
        return {"unpriced": f"cold start of {unit.get('kind')} never measured", "warm": warm}
    age = _number(node.get("snapshot_age_s")) or 0.0
    gone = min(1.0, age / IDLE_FLOOR_S) if warm and not unit.get("busy") else 0.0 if warm else 1.0
    weight = URGENCY.get(req.get("urgency"), URGENCY["interactive"])
    harm, out = 0.0, []
    if not warm:
        mem = node.get("device_mem") or (node.get("load") or {}).get("device") or {}
        need, free = _number(unit.get("footprint")), _number((mem or {}).get("free"))
        if need is None or free is None:
            return {"unpriced": "free memory never measured", "warm": warm}
        if free < need:
            out = _displaced(problem, facts.get("fleet.host_id"), node, need, free, unit.get("priority", 100))
            for u in out:
                back = _number(u.get("reload_s"))
                if back is None:
                    return {"unpriced": f"reload of {u.get('kind')} never measured", "warm": warm}
                harm += URGENCY["normal"] * back
    travel, expected = ROUND_TRIPS * distance / 1000.0, gone * load
    return {"cost_s": round(weight * (travel + expected) + harm, 2), "warm": warm,
            "travel_s": round(travel, 2), "load_s": round(expected, 2), "harm_s": round(harm, 2),
            **({"displaces": [u.get("kind") for u in out]} if out else {})}


def waiting_cost(problem: dict) -> dict:
    from .placement_default import default_v1
    default = [r["id"] for r in default_v1(problem)["ranking"]]
    cands = {c["id"]: c for c in problem.get("candidates") or []}
    prices = {cid: price(problem, cands[cid]) for cid in default}
    priced = sorted((cid for cid in default if "cost_s" in prices[cid]),
                    key=lambda cid: (prices[cid]["cost_s"], default.index(cid)))
    order = priced + [cid for cid in default if cid not in priced]
    if default and priced:
        first = prices[default[0]].get("cost_s")
        if first is None or first - prices[priced[0]]["cost_s"] < max(MARGIN_S, MARGIN_SHARE * first):
            order = [default[0]] + [cid for cid in order if cid != default[0]]
    ranking = [{"id": cid, "score": -prices[cid]["cost_s"] if "cost_s" in prices[cid] else None,
                "explain": prices[cid]} for cid in order]
    if ranking:
        # Cold nodes the default holds back while anything is warm are not eligible, so they
        # cannot be ranked; say so when one of them would have been cheaper.
        held = {cid: p for cid, c in cands.items()
                if str(c.get("ineligible_reason") or "").startswith(HELD_BACK)
                and "cost_s" in (p := price(problem, c))}
        best = min(held, key=lambda cid: held[cid]["cost_s"], default=None)
        first = ranking[0]["explain"].get("cost_s")
        if best and first is not None and held[best]["cost_s"] < first:
            ranking[0]["explain"] = {**ranking[0]["explain"], "held_back_cheaper": {"id": best, **held[best]}}
    return {"ranking": ranking}


placement.register(NAME, waiting_cost)


def main(argv=None) -> int:
    """python -m livestack_node.placement_cost <placement.jsonl>... [--cold-start target=seconds]...

    Replay logged decisions: how often it agrees with what was chosen, and what it would have
    saved where it does not. `--cold-start` supplies a figure the logged problems predate."""
    import argparse
    import collections
    import json
    ap = argparse.ArgumentParser(description=main.__doc__)
    ap.add_argument("files", nargs="+")
    ap.add_argument("--cold-start", action="append", default=[])
    a = ap.parse_args(argv)
    known = {t: float(s) for t, s in (x.rsplit("=", 1) for x in a.cold_start)}
    tally, moves, saved = collections.Counter(), collections.Counter(), collections.defaultdict(list)
    for path in a.files:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    tally["unreadable"] += 1
                    continue
                if row.get("event") != "decision" or not (row.get("problem") or {}).get("candidates"):
                    continue
                problem, tally["decisions"] = row["problem"], tally["decisions"] + 1
                for c in problem["candidates"]:
                    if c["id"] in known:
                        node = (c.get("facts") or {}).get("fleet.node") or {}
                        for u in node.get("units") or []:
                            node.setdefault("load", {}).setdefault("cold_start_s", {}).setdefault(
                                u.get("kind"), {"value": known[c["id"]]})
                ranking = waiting_cost(problem)["ranking"]
                if not ranking:
                    tally["nothing eligible"] += 1
                    continue
                was = next((r["explain"] for r in ranking if r["id"] == row.get("chosen")), {})
                top = ranking[0]
                better = top["explain"].get("held_back_cheaper")
                pick = (better["id"], better) if better else (top["id"], top["explain"])
                if "cost_s" not in was:
                    tally["chosen unpriced"] += 1
                elif pick[0] == row.get("chosen"):
                    tally["agrees"] += 1
                else:
                    tally["differs"] += 1
                    move = f"{row.get('chosen')} -> {pick[0]}"
                    moves[move] += 1
                    saved[move].append(was["cost_s"] - pick[1]["cost_s"])
    print(json.dumps({**tally, "moves": {m: {"count": n, "mean_saving_s": round(sum(saved[m]) / n, 2)}
                                         for m, n in moves.most_common()}}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
