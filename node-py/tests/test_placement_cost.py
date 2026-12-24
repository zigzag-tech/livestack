"""`waiting-cost@1`: the cheapest wait wins, an unmeasured one never does."""
import collections
import json
import types

import pytest

from livestack_node import placement, placement_cost, process_node
from livestack_node.placement_default import problem_from_fleet

GB = 1e9
NEAR, FAR, FULL = "http://near:1", "http://far:1", "http://full:1"


def node(url, device, *, warm=False, cold_start=2.0, free=20.0, age=0.0):
    return {"peer": url + "/livestack", "state": "fresh", "ready": True, "device_id": device, "kinds": ["speech-x"],
            "snapshot_age_s": age, "device_mem": {"free": {"vram_bytes": free * GB}},
            "load": {"in_flight": 0, **({"cold_start_s": {"u": {"value": cold_start, "sample_count": 5}}}
                                        if cold_start is not None else {})},
            "units": [{"kind": "u", "priority": 10, "resident": warm, "busy": False,
                       "footprint": {"vram_bytes": 5 * GB}}]}


def chat(device, reload_s=10.0):
    return {"peer": "http://chat:1/livestack", "state": "fresh", "ready": True, "device_id": device, "kinds": ["llm"],
            "inventory": {"units": {"big": {"llm": {"load_s": {"value": reload_s}}}}} if reload_s else {},
            "units": [{"kind": "big", "priority": 110, "resident": True, "busy": False,
                       "footprint": {"vram_bytes": 28 * GB}, "attributes": {"class": "llm"}}]}


def problem(hosts, links):
    view = {"generated_at": 1.0, "hosts": {h: {"nodes": n, "links": {}} for h, n in hosts.items()}}
    view["hosts"]["me"] = {"nodes": [], "links": links}
    return problem_from_fleet(view, "speech-x", vantage="host:me", require=None, prefer=[], regions=None,
                              expected_tokens=None, now=1.0)[0]


def ranked(p):
    out = placement_cost.waiting_cost(p)
    assert placement.validate_ranking(p, out) is None
    return out["ranking"]


def test_free_room_beats_an_eviction_and_says_what_leaves():
    p = problem({"a": [node(FULL, "a/0", free=4.0), chat("a/0")], "b": [node(NEAR, "b/0")]}, {"a": 10, "b": 10})
    r = ranked(p)
    assert [x["id"] for x in r] == [NEAR, FULL]
    assert r[1]["explain"]["displaces"] == ["big"] and r[1]["explain"]["harm_s"] == pytest.approx(2.0)


def test_an_old_view_of_a_loaded_unit_costs_part_of_its_reload():
    p = problem({"far": [node(FAR, "f/0", warm=True, cold_start=35.0, age=30.0)]}, {"far": 955})
    e = ranked(p)[0]["explain"]
    assert e["load_s"] == pytest.approx(17.5) and e["travel_s"] == pytest.approx(2.87, abs=.01)


def test_a_cheaper_cold_node_the_default_holds_back_is_reported_not_ranked():
    # 150 ms keeps the default's warm-first rule in force.
    p = problem({"far": [node(FAR, "f/0", warm=True, cold_start=35.0, age=30.0)],
                 "near": [node(NEAR, "n/0", cold_start=1.8)]}, {"far": 150, "near": 10})
    r = ranked(p)
    assert [x["id"] for x in r] == [FAR]
    assert r[0]["explain"]["held_back_cheaper"]["id"] == NEAR


@pytest.mark.parametrize("hosts,why", [
    ({"a": [node(FULL, "a/0", cold_start=None)]}, "cold start"),
    ({"a": [node(FULL, "a/0", free=4.0), chat("a/0", reload_s=None)]}, "reload of big"),
])
def test_what_nobody_measured_is_unpriced_never_free(hosts, why):
    e = ranked(problem(hosts, {"a": 10}))[0]["explain"]
    assert why in e["unpriced"] and "cost_s" not in e


def test_an_unpriced_default_choice_or_a_small_gain_changes_nothing():
    unpriced = problem({"a": [node(NEAR, "a/0", cold_start=None)], "b": [node(FAR, "b/0")]}, {"a": 10, "b": 120})
    assert ranked(unpriced)[0]["id"] == NEAR
    close = problem({"a": [node(NEAR, "a/0", cold_start=2.2)], "b": [node(FAR, "b/0", cold_start=2.0)]}, {"a": 10, "b": 20})
    default = placement._REGISTRY[placement.DEFAULT_RANKER].fn(close)["ranking"][0]["id"]
    assert ranked(close)[0]["id"] == default


def test_shadow_is_logged_and_never_acted_on(monkeypatch):
    rows = []
    monkeypatch.setattr(placement, "_LOG", types.SimpleNamespace(record=lambda **f: rows.append(f)))
    monkeypatch.setenv("HARMONY_PLACEMENT_SHADOW", json.dumps({"speech-x": placement_cost.NAME}))
    p = problem({"a": [node(NEAR, "a/0", cold_start=30.0)], "b": [node(FAR, "b/0", cold_start=1.0)]}, {"a": 10, "b": 120})
    d = placement.run(p)
    assert d["ranker"] == "default-v1" and d["chosen"] == NEAR
    assert d["shadow"]["ranking"][0]["id"] == FAR and rows[0]["shadow"] == d["shadow"]


def test_a_node_publishes_its_cold_starts_and_keeps_them_over_a_restart(tmp_path):
    path = tmp_path / "log.jsonl"
    rows = [dict(unit="u", cold=True, outcome="served", waited_s=w) for w in (1.0, 2.0, 9.0)]
    rows += [dict(unit="u", cold=False, outcome="served", waited_s=.1), dict(unit="u", cold=True, outcome="refused", waited_s=50)]
    path.write_text("\n".join(map(json.dumps, rows)) + "\n{torn")
    waits = process_node.cold_waits_from(types.SimpleNamespace(writer=object(), path=path))
    fake = types.SimpleNamespace(cold_waits={**waits, "never": collections.deque()})
    assert process_node.ProcessNode.cold_start_s(fake) == {"u": {"value": 2.0, "sample_count": 3}}
    assert process_node.cold_waits_from(types.SimpleNamespace(writer=None, path=path)) == {}


def test_price_falls_back_to_probe_ms_when_link_distance_missing():
    problem = {"kind": "polyasr", "request": {}}
    candidate = {"facts": {
        "distance_ms": None,
        "fleet.node": {
            "probe_ms": 40.0,
            "units": [{"kind": "asr", "resident": True, "priority": 10}],
            "load": {"cold_start_s": {"asr": {"value": 5.0, "sample_count": 3}}},
        },
    }}
    p = placement_cost.price(problem, candidate)
    assert "cost_s" in p, p
    assert abs(p["travel_s"] - 0.12) < 0.01


def test_price_reads_free_memory_from_load_device_when_device_mem_absent():
    problem = {"kind": "polyasr", "request": {}}
    candidate = {"facts": {
        "distance_ms": 20.0,
        "fleet.node": {
            "units": [{"kind": "asr", "resident": False, "priority": 10,
                       "footprint": {"vram_bytes": 100}}],
            "load": {
                "cold_start_s": {"asr": {"value": 5.0, "sample_count": 2}},
                "device": {"capacity": {"vram_bytes": 1000}, "free": {"vram_bytes": 500}},
            },
        },
    }}
    p = placement_cost.price(problem, candidate)
    assert "cost_s" in p, p
