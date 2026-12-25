"""fleet_mcp: the add-a-model runbook, vocabulary and fit/match checks the broker serves."""
import json

import pytest

from livestack_node import fleet_mcp as m

GIB = 1024 ** 3


def _node(peer, device, units, cap=24, free=2, state="fresh"):
    return {"peer": peer, "state": state, "device_id": device,
            "device_mem": {"capacity": cap * GIB, "free": free * GIB}, "units": units}


def _unit(kind, vram_gb, attrs, resident=False, residency=2):
    return {"kind": kind, "footprint": {"vram_bytes": vram_gb * GIB}, "attributes": attrs,
            "resident": resident, "residency": residency}


VIEW = {"plan_lease_states": {"node_g": {}, "leaky": {}, "tower": {}}, "hosts": {
    "node_g": {"nodes": [_node("http://w:8188/livestack", "node_g/gpu0", [
        dict(_unit("flash_next", 21, {"class": "llm", "params_b": 125, "thinking": True}, resident=True),
             busy=False, priority=110)])]},
    "leaky": {"nodes": [_node("http://l:8188/livestack", "leaky/gpu0", [
        _unit("flash_next", 19, {"class": "llm", "params_b": 125})], cap=32, free=31)]},
    "tower": {"nodes": [
        _node("http://t:8201/livestack", "tower/gpu1", [
            _unit("ocr2", 6, {"class": "llm", "params_b": 3, "ocr": True})], free=10),
        _node("http://t:8766/livestack", "tower/gpu0", [
            _unit("asr", 8, {"class": "asr"}, resident=True, residency=0)], cap=24, free=6),
        _node("http://gone:1/livestack", "tower/gpu2", [_unit("ghost", 1, {"class": "x"})], state="mia")]},
}}


def test_vocabulary_lists_classes_attributes_and_skips_unreachable_nodes():
    v = m.vocabulary(VIEW)
    assert v["classes"] == ["asr", "llm"]              # `x` is on a mia node: not listed
    assert "params_b" in v["attributes"] and 125 in v["attributes"]["params_b"]["values"]
    assert v["kinds"]["flash_next"] == ["leaky", "node_g"]
    assert v["devices"]["node_g/gpu0"]["units"][0]["kind"] == "flash_next"


def test_plan_requires_kind_host_footprint_and_class():
    r = m.plan_unit(VIEW, {"attributes": {}})
    assert not r["ok"]
    text = " ".join(r["errors"])
    assert "`kind`" in text and "`host`" in text and "footprint" in text and "attributes.class" in text


def test_plan_flags_collision_and_misspelt_attribute():
    r = m.plan_unit(VIEW, {"kind": "flash_next", "host": "node_g", "footprint": {"vram_gb": 1},
                           "attributes": {"class": "llm", "param_b": 7}})
    assert any("already declared on node_g" in e for e in r["errors"])
    assert any("`param_b`" in w and "`params_b`" in w for w in r["warnings"])


def test_plan_fit_verdicts_and_only_resident_copy_warning():
    # node_g: 2 GiB free, the only RESIDENT flash_next lives there.
    r = m.plan_unit(VIEW, {"kind": "sr", "host": "node_g", "footprint": {"vram_gb": 12},
                           "attributes": {"class": "imagegen", "task": "upscale"}})
    assert r["ok"] and r["fit"][0]["verdict"] == "fits_after_eviction"
    assert any("ONLY resident `flash_next`" in w for w in r["warnings"])
    assert any("router does not forward" in w for w in r["warnings"])     # new, unrouted class
    # leaky: 31 GiB free -> fits now; too big -> never fits, which is an error.
    assert m.plan_unit(VIEW, {"kind": "sr", "host": "leaky", "footprint": {"vram_gb": 12},
                              "attributes": {"class": "imagegen"}})["fit"][0]["verdict"] == "fits_now"
    big = m.plan_unit(VIEW, {"kind": "sr", "host": "leaky", "footprint": {"vram_gb": 40},
                             "attributes": {"class": "imagegen"}})
    assert big["fit"][0]["verdict"] == "never_fits" and not big["ok"]


def test_plan_hard_pin_blocks_and_exclusive_note():
    r = m.plan_unit(VIEW, {"kind": "big", "device_id": "tower/gpu0", "footprint": {"vram_gb": 20},
                           "attributes": {"class": "imagegen"}, "exclusive_device": True})
    row = r["fit"][0]
    assert row["verdict"] == "blocked_by_pins"
    assert "asr" in row["exclusive_note"]


def test_plan_warns_when_generic_demand_would_reach_the_new_unit():
    r = m.plan_unit(VIEW, {"kind": "tiny", "host": "leaky", "footprint": {"vram_gb": 4},
                           "attributes": {"class": "llm", "params_b": 4}})
    assert r["callers"]["generic"]["reaches_new_unit"] and r["callers"]["generic"]["existing_matches"]
    assert any("generic demand `require:class=llm`" in w for w in r["warnings"])
    # A caller_need does not hide the generic check, and a need that misses the new unit is an error.
    r = m.plan_unit(VIEW, {"kind": "tiny", "host": "leaky", "footprint": {"vram_gb": 4},
                           "attributes": {"class": "llm", "params_b": 4}, "caller_need": "class=llm,params_b=4"})
    assert r["ok"] and r["callers"]["selects_new_unit"] and r["callers"]["generic"]["reaches_new_unit"]
    assert any("generic demand" in w for w in r["warnings"])
    r = m.plan_unit(VIEW, {"kind": "tiny", "host": "leaky", "footprint": {"vram_gb": 4},
                           "attributes": {"class": "llm", "params_b": 4}, "caller_need": "class=llm,params_b=9"})
    assert not r["ok"] and any("does not select the new unit" in e for e in r["errors"])


def test_match_interval_specialist_and_inexpressible():
    r = m.match(VIEW, "require:class=llm,params_b=[100,]")
    assert sorted(h["unit"] for h in r["matches"]) == ["leaky/flash_next", "node_g/flash_next"]
    r = m.match(VIEW, "class=llm,params_b=(,10]")
    assert r["matches"] == []                            # ocr2 is specialist-only
    assert any("specialist-only" in x["why"] for x in r["non_matches"])
    assert [h["unit"] for h in m.match(VIEW, {"class": "llm", "ocr": True})["matches"]] == ["tower/ocr2"]
    r = m.match(VIEW, "require:class=llm,param_b=7")
    assert r["inexpressible"]["attributes"] == ["param_b"]
    assert "params_b" in r["inexpressible"]["close_known"]["param_b"]
    with pytest.raises(ValueError):
        m.match(VIEW, "require:params_b~7")


def test_match_follows_the_planner_unguided_image_specialist_exception():
    flux = {"class": "imagegen", "task": ["text_to_image", "inpaint"], "model": "black-forest-labs/FLUX.2-dev",
            "quantization": "int8", "depth_guide": True, "inpaint": True, "unguided": True}
    view = {"hosts": {"tower": {"nodes": [_node("http://t:8217/livestack", "tower/gpu1", [_unit("flux", 38, flux)])]}}}
    plain = {"class": "imagegen", "task": "text_to_image", "quantization": "int8"}
    assert m.match(view, plain)["matches"] == []         # generic image demand stays off the specialist
    pinned = {**plain, "model": "black-forest-labs/FLUX.2-dev"}
    assert [h["unit"] for h in m.match(view, pinned)["matches"]] == ["tower/flux"]
    assert "trial" in m.SPECIALIST_ONLY_ATTRS and "upscale" in m.SPECIALIST_ONLY_ATTRS


def test_merged_view_adds_other_brokers_nodes_and_reports_sources():
    mv = m.MergedView(lambda: VIEW, [])
    mv.remote["http://na/fleet"] = {"hosts": {
        "node_g": {"nodes": [VIEW["hosts"]["node_g"]["nodes"][0]]},         # duplicate peer: not added twice
        "joe": {"nodes": [_node("http://j:8210/livestack", "joe/gpu0",
                                [_unit("z_image", 9, {"class": "imagegen"})])]}}}
    mv.status["http://na/fleet"] = "ok"
    v = mv()
    assert len(v["hosts"]["node_g"]["nodes"]) == 1
    assert "imagegen" in m.vocabulary(v)["classes"]
    assert v["sources"]["http://na/fleet"] == "ok"


def test_runbook_ships_with_the_package():
    assert "add-model" in m.runbooks()
    assert "Pick the route" in m.runbook_text("add-model")


fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture()
def client():
    app = fastapi.FastAPI()
    m.mount(app, lambda: VIEW)
    return TestClient(app)


def _rpc(client, method, params=None, mid=1):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}},
                    headers={"accept": "application/json, text/event-stream"})
    assert r.status_code == 200, r.text
    return r.json()


def test_mcp_handshake_tools_resources_prompts(client):
    init = _rpc(client, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                       "clientInfo": {"name": "t", "version": "0"}})
    assert init["result"]["protocolVersion"] == "2025-06-18"
    assert set(init["result"]["capabilities"]) == {"tools", "resources", "prompts"}
    note = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert note.status_code == 202
    names = [t["name"] for t in _rpc(client, "tools/list")["result"]["tools"]]
    assert names == ["harmony_runbook", "harmony_vocabulary", "harmony_plan_unit", "harmony_match_need"]
    out = _rpc(client, "tools/call", {"name": "harmony_runbook", "arguments": {}})["result"]
    assert "Pick the route" in out["content"][0]["text"]
    out = _rpc(client, "tools/call", {"name": "harmony_match_need", "arguments": {"need": "params_b~1"}})
    assert out["result"]["isError"]
    res = _rpc(client, "resources/read", {"uri": "harmony://runbooks/add-model"})
    assert "Prove it" in res["result"]["contents"][0]["text"]
    p = _rpc(client, "prompts/get", {"name": "add-model", "arguments": {"what": "SeedVR2"}})
    assert "SeedVR2" in p["result"]["messages"][0]["content"]["text"]
    assert _rpc(client, "nope")["error"]["code"] == -32601
    assert client.get("/mcp").status_code == 405


def test_plain_http_mirrors(client):
    assert client.get("/fleet/units/vocabulary").json()["classes"] == ["asr", "llm"]
    assert client.post("/fleet/units/plan", json={"attributes": {}}).json()["ok"] is False
    assert client.post("/fleet/units/match", json={"need": "class=asr"}).json()["matches"][0]["unit"] == "tower/asr"
    assert client.post("/fleet/units/match", json={"need": "x~1"}).status_code == 400
    assert "Pick the route" in client.get("/runbooks/add-model").text
    assert client.get("/runbooks/nope").status_code == 404



@pytest.mark.parametrize("shape", ["resources", "mixed", "full", "unknown", "invalid-free"])
def test_plan_for_resource_shaped_gpu_via_both_surfaces(client, monkeypatch, shape):
    # The speech and perception node on the second chip inference candidate
    # reports resource vectors in load.device. The LLM facade reports scalars.
    data = {"capacity": {"vram_bytes": 24 * GIB}, "free": {"vram_bytes": 23 * GIB}}
    if shape == "mixed":
        data["capacity"] = 24 * GIB
    elif shape == "full":
        data["free"] = {"vram_bytes": 0}
    elif shape == "invalid-free":
        data["free"] = {"vram_bytes": -1}
    elif shape == "unknown":
        data["capacity"] = {"ram_bytes": 64 * GIB}
        data["free"] = {"vram_bytes": False}
    gpu = _node("http://t:8123/livestack", "tower/gpu0",
                [_unit("speech", 8, {"class": "asr"}, residency=2)])
    gpu.pop("device_mem")
    gpu["load"] = {"device": data}
    monkeypatch.setitem(VIEW["hosts"], "tower", {"nodes": [gpu]})
    proposal = {"kind": "other", "host": "tower", "device_id": "tower/gpu0",
                "attributes": {"class": "llm"}, "footprint": {"vram_gb": 21.5}}
    rpc = _rpc(client, "tools/call", {"name": "harmony_plan_unit", "arguments": proposal})
    http = client.post("/fleet/units/plan", json=proposal)
    assert http.status_code == 200
    assert json.loads(rpc["result"]["content"][0]["text"]) == http.json()
    row, = http.json()["fit"]
    card = client.get("/fleet/units/vocabulary").json()["devices"]["tower/gpu0"]
    if shape == "unknown":
        assert row["verdict"] == "unknown"
        assert card["capacity_bytes"] is None and card["free_bytes"] is None
    elif shape == "invalid-free":
        assert row["verdict"] == "unknown" and card["free_bytes"] is None
    else:
        assert card["capacity_bytes"] == 24 * GIB
        assert card["free_bytes"] == (0 if shape == "full" else 23 * GIB)
        assert row["verdict"] == "insufficient_room"


@pytest.mark.parametrize("case", [
    "small", "busy", "loading", "spanning", "pinned", "higher_priority", "equal_priority",
    "duplicate", "busy_replica", "older_measurement", "exclusive_busy", "exclusive_idle",
    "sufficient", "exact", "one_byte_short", "no_state", "other_card",
])
def test_plan_eviction_requires_measured_room(client, monkeypatch, case):
    # Replay the observed device sizes through both public interfaces. Synthetic
    # duplicates and byte boundaries cannot be produced deterministically by a live GPU.
    # For the exact case, 4.5 free plus 17 reclaimed covers the 21.5 GiB unit.
    # Reclaim the default decimal reserve as well.
    amount = {"small": 1.5, "spanning": 40.9, "duplicate": 10, "other_card": 10}.get(case, 17 + 2_000_000_000 / GIB)
    unit = dict(_unit("resident", amount, {"class": "embed"}, True), busy=case == "busy",
                loading=case == "loading", priority=130)
    if case == "no_state":
        unit.pop("busy")
    if case == "pinned":
        unit["residency"] = 0
    if case in ("higher_priority", "equal_priority"):
        unit["priority"] = 30 if case == "higher_priority" else 110
    card = "tower/gpu1"
    free = 4.5 * GIB - int(case == "one_byte_short")
    if case.startswith("exclusive"):
        free = 23 * GIB
        unit.update(priority=30, footprint={"vram_bytes": GIB}, busy=case == "exclusive_busy")
    first = _node("http://t:8123/livestack", card, [unit], free=free / GIB)
    nodes = [first]
    if case in ("duplicate", "busy_replica", "older_measurement", "other_card"):
        second = dict(unit, busy=case == "busy_replica")
        if case == "other_card":
            second["kind"] = "other"
        nodes.append(_node("http://t:8124/livestack", "tower/gpu2" if case == "other_card" else card,
                           [second], free=3 if case == "older_measurement" else 4.5))
    if case == "sufficient":
        first["units"].extend([dict(_unit("held", 0.5, {"class": "asr"}, True, 0), busy=False),
                               dict(_unit("extra", 0.5, {"class": "embed"}, True), busy=False, priority=120)])
    monkeypatch.setitem(VIEW["hosts"], "tower", {"nodes": nodes})
    body = {"kind": "trial", "host": "tower", "device_id": card, "attributes": {"class": "llm"},
            "footprint": {"vram_gb": 21.5}, "priority": 110, "exclusive_device": case.startswith("exclusive")}
    rpc = _rpc(client, "tools/call", {"name": "harmony_plan_unit", "arguments": body})
    report = client.post("/fleet/units/plan", json=body).json()
    assert json.loads(rpc["result"]["content"][0]["text"]) == report
    row, = report["fit"]
    warnings = " ".join(report["warnings"])
    if case in ("sufficient", "exact", "exclusive_idle"):
        assert row["verdict"] == "fits_after_eviction" and report["ok"]
        assert "ONLY resident `resident`" in warnings
        assert "held" not in warnings and "extra" not in warnings
    else:
        assert row["verdict"] == ("blocked_by_pins" if case == "pinned" else "insufficient_room")
        assert "ONLY resident" not in warnings
        assert not report["ok"]
        if case == "small":
            assert "1.5 GiB" in row["why"] and "4.5 GiB" in row["why"]


@pytest.mark.parametrize("size,free,verdict", [
    (int(21.5 * GIB), 23859 * (1 << 20), "insufficient_room"),
    (int(21.25 * GIB), 23859 * (1 << 20), "fits_now"),
    (20 * GIB, 20 * GIB + 2_000_000_000, "fits_now"),
    (20 * GIB, 20 * GIB + 1_999_999_999, "insufficient_room"),
    (GIB // 2, GIB, "fits_now"),
    (GIB // 2, GIB - 1, "insufficient_room"),
])
def test_declared_room_matches_host_plan(client, monkeypatch, size, free, verdict):
    # A one-byte boundary cannot be held steady on live hardware. Run both
    # endpoints against the same reading as an isolated, non-dispatching host.
    from livestack_node.hostbroker import HostBroker
    from livestack_node.planner import Device, Unit, WorldState, _World

    host = HostBroker(dispatch=False)
    device = Device("tower/gpu0", "tower", {"vram_bytes": 24 * GIB},
                    reserved={"vram_bytes": host.default_capacity["reserved"]})
    proposal = Unit("trial", {"vram_bytes": size})
    state = WorldState((device,), {proposal.kind: proposal},
                       measured_free={device.id: {"vram_bytes": free}})
    plan = _World(state)
    initial = plan.free(device.id, proposal)["vram_bytes"]
    node = _node("http://t:8123/livestack", device.id, [_unit("speech", 8, {"class": "asr"})],
                 free=free / GIB)
    monkeypatch.setitem(VIEW["hosts"], "tower", {"nodes": [node]})
    before = json.dumps(VIEW, sort_keys=True)
    body = {"kind": proposal.kind, "host": "tower", "device_id": device.id,
            "attributes": {"class": "llm"}, "footprint": proposal.footprint}
    rpc = _rpc(client, "tools/call", {"name": "harmony_plan_unit", "arguments": body})
    report = client.post("/fleet/units/plan", json=body).json()
    assert json.loads(rpc["result"]["content"][0]["text"]) == report
    row, = report["fit"]
    assert (row["verdict"] == "fits_now") == (size <= initial)
    assert row["verdict"] == verdict
    assert report["ok"] == (size <= initial)
    if not report["ok"]:
        assert "deploy" not in report["next"]
    assert row["assumed_reserve_bytes"] == free - initial
    assert json.dumps(VIEW, sort_keys=True) == before


def test_plan_schema_exposes_unit_priority(client):
    tool, = (t for t in _rpc(client, "tools/list")["result"]["tools"] if t["name"] == "harmony_plan_unit")
    assert tool["inputSchema"]["properties"]["priority"]["type"] == "integer"
    bad = {"kind": "new", "host": "leaky", "attributes": {"class": "llm"},
           "priority": False, "footprint": {"vram_gb": 8}}
    report = client.post("/fleet/units/plan", json=bad).json()
    assert not report["ok"] and "priority" in " ".join(report["errors"])
