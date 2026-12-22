"""The unit catalog (fleet placement increment 1): read-only, one row per unit by what it
IS, built from what nodes report and kept while a node is down."""
import pytest

from livestack_node.hostbroker import HostBroker, peer_key
from livestack_node.planner import Device, Unit
from livestack_node.unit_catalog import UnitCatalog, identity_of, merge, unit_id

from test_hostbroker import FakePeer

GB = 1e9
INK = dict(attributes={"class": "llm", "model": "thinkingmachines/Inkling-2-Mini", "quant": "q4",
                       "max_concurrent": 2, "thinking_off": False}, engine="llamacpp")


def test_one_unit_under_two_names_on_two_hosts_is_one_row_and_capacity_is_not_identity():
    a = Unit("inkling_mini", {"vram_bytes": 23 * GB}, **INK)
    b = Unit("inkling", {"vram_bytes": 24 * GB},
             **{**INK, "attributes": {**INK["attributes"], "max_concurrent": 1}})
    other = Unit("inkling_q8", {"vram_bytes": 30 * GB},
                 **{**INK, "attributes": {**INK["attributes"], "quant": "q8"}})
    assert unit_id(identity_of(a)) == unit_id(identity_of(b)) != unit_id(identity_of(other))
    one, two = UnitCatalog(), UnitCatalog()
    one.observe([("inkling_mini", a, "whitby", "n1")])
    two.observe([("inkling", b, "leaky", "n2"), ("inkling_q8", other, "leaky", "n2")])
    fleet = merge([one.view(), two.view()])
    assert len(fleet) == 2
    row = next(r for r in fleet if "inkling_mini" in r["names"])
    assert row["names"] == ["inkling", "inkling_mini"]
    assert {v["host"] for v in row["served_by"].values()} == {"whitby", "leaky"}
    assert row["footprint"]["vram_bytes"] == 24 * GB            # the largest seen


def test_the_catalog_survives_a_restart_and_an_unlabelled_unit_is_not_listed(tmp_path):
    path = tmp_path / "cat.json"
    c = UnitCatalog(path)
    c.observe([("inkling_mini", Unit("inkling_mini", {"vram_bytes": 1}, **INK), "h", "n"),
               ("mystery", Unit("mystery", {"vram_bytes": 1}), "h", "n")])
    again = UnitCatalog(path).view()
    assert [r["names"] for r in again] == [["inkling_mini"]]


def test_a_host_broker_builds_its_catalog_from_its_nodes_and_places_nothing():
    unit = Unit("inkling_mini", {"vram_bytes": 20 * GB}, **INK)
    peer = FakePeer("h", "h/gpu0", unit)
    broker = HostBroker([Device("h/gpu0", "h", {"vram_bytes": 24 * GB})], [peer], clock=lambda: 1.0)
    broker.catalog = UnitCatalog()
    broker.plan_and_apply([])
    rows = broker.catalog.view()
    assert rows and rows[0]["names"] == ["inkling_mini"] and peer.calls == []


def test_the_endpoint_lists_this_host_and_merges_linked_hosts(monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from livestack_node import hostd
    from test_hostd_admit_wait import _Broker

    b = _Broker(grant_after=0)
    b.host_id = "whitby"
    b.catalog = UnitCatalog()
    b.catalog.observe([("inkling_mini", Unit("inkling_mini", {"vram_bytes": 1}, **INK), "whitby", "n")])
    b.link_peers = ["leaky=http://leaky:8799", "down=http://down:8799"]
    remote = UnitCatalog()
    remote.observe([("inkling", Unit("inkling", {"vram_bytes": 2}, **INK), "leaky", "m")])

    def fake(url, timeout=5):
        if "leaky" in url:
            return {"host": "leaky", "units": remote.view()}
        raise OSError("connection refused")
    monkeypatch.setattr(hostd, "_http_json", fake)
    c = TestClient(hostd.build_app(b))
    assert [r["names"] for r in c.get("/harmony/units").json()["units"]] == [["inkling_mini"]]
    fleet = c.get("/harmony/units?scope=fleet").json()
    assert fleet["hosts"] == ["whitby", "leaky"] and fleet["unreachable"][0]["host"] == "down"
    assert [r["names"] for r in fleet["units"]] == [["inkling", "inkling_mini"]]


def test_a_declared_unit_is_listed_before_any_node_serves_it_and_merges_when_one_does(tmp_path):
    """openspec 3.1: a unit is declared once; the catalog lists it, then nodes join it."""
    from livestack_node.planner import Unit
    from livestack_node.unit_catalog import UnitCatalog, unit_id, identity_of
    cat = UnitCatalog(tmp_path / "c.json")
    row = cat.declare({"names": ["qwen_image_2512"], "attributes": {"class": "imagegen", "model": "Qwen/Qwen-Image-2512"},
                       "footprint": {"vram_bytes": 20.5e9}, "launch": {"kind": "imagegen", "argv": ["py"]}}, by="ops")
    assert row["served_by"] == {} and row["footprint_source"] == "declared" and row["declared"]["by"] == "ops"
    u = Unit("qwen_image_2512", {"vram_bytes": 21e9}, attributes={"class": "imagegen", "model": "Qwen/Qwen-Image-2512"})
    assert unit_id(identity_of(u)) == row["unit_id"]
    cat.observe([("qwen_image_2512", u, "xc", "http://xc:8210/livestack")])
    merged = next(r for r in cat.view() if r["unit_id"] == row["unit_id"])
    assert merged["declared"]["launch"]["kind"] == "imagegen" and "xc|http://xc:8210/livestack" in merged["served_by"]
    assert merged["footprint"]["vram_bytes"] == 21e9                  # the larger figure
    import pytest
    with pytest.raises(ValueError):
        cat.declare({"names": ["x"], "attributes": {}})
    assert UnitCatalog(tmp_path / "c.json").view()[0]["declared"]["by"] == "ops"   # kept


def test_the_endpoint_and_the_importer_declare_units(tmp_path, monkeypatch):
    import json
    import pytest
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from livestack_node import hostd
    from livestack_node.unit_catalog import UnitCatalog, declaration_from_config
    from test_hostd_admit_wait import _Broker
    b = _Broker(grant_after=0)
    b.host_id, b.link_peers, b.link_ms = "fleet", [], {}
    b.catalog = UnitCatalog()
    c = TestClient(hostd.build_app(b))
    cfg = {"host_id": "xc", "node_id": "xc:8217", "kind": "imagegen", "port": 8217, "worker_port": 28217,
           "argv": ["py", "-m", "w"], "cwd": "/w", "env": {}, "default_unit": "flux",
           "units": [{"kind": "flux", "footprint": {"vram_bytes": 38e9}, "attributes": {"class": "imagegen"}},
                     {"kind": "bare", "footprint": {"vram_bytes": 1}}]}
    decls = declaration_from_config(cfg)
    assert [d["names"] for d in decls] == [["flux"]] and decls[0]["launch"]["worker_port"] == 28217
    r = c.post("/harmony/units", json=decls[0]).json()
    assert r["names"] == ["flux"] and c.get("/harmony/units").json()["units"][0]["unit_id"] == r["unit_id"]
    assert c.post("/harmony/units", json={"names": ["x"], "attributes": {}}).status_code == 400


def test_a_harmony_llm_unit_file_round_trips_through_the_catalog():
    """openspec 3.5: llm-units.json is declared once and generated back identically."""
    from livestack_node.catalog_node import host_files
    from livestack_node.unit_catalog import UnitCatalog, declarations_from_llm_units
    rows = [{"name": "inkling_mini", "model": "m", "port": 8192, "footprint_gb": 22, "ram_gb": 12,
             "engine": "llamacpp", "attributes": {"class": "llm", "family": "inkling"}},
            {"name": "embed_multi", "model": "e", "port": 8193, "footprint_gb": 3,
             "attributes": {"class": "embed"}}]
    cat = UnitCatalog()
    for d in declarations_from_llm_units(rows, "w", "http://w:8188/livestack"):
        cat.declare(d)
    assert host_files(cat.view(), "w") == {"llm-units.json": rows}
    from livestack_node.planner import Unit
    cat.observe([("inkling_mini", Unit("inkling_mini", {"vram_bytes": 1}, engine="llamacpp",
                                        attributes={"class": "llm", "family": "inkling"}),
                  "w", "http://w:8188/livestack")])                 # the node reports no recipe
    assert host_files(cat.view(), "w") == {"llm-units.json": rows}


def test_a_stopped_facade_imported_with_its_host_gets_its_unit_file(tmp_path, monkeypatch):
    """xc-tower-ubuntu 2026-12-04: four stopped user-unit facades had no live recipe in the
    catalog, so --import alone gave --host-files nothing to generate them from. Imported with
    --host and --node-host, each is declared as served by its node and regenerated."""
    import json
    from livestack_node import unit_catalog
    from livestack_node.catalog_node import host_files
    from livestack_node.unit_catalog import UnitCatalog
    cfg = {"host_id": "xc", "node_id": "xc:8224", "kind": "polytts", "port": 8224, "worker_port": 28224,
           "argv": ["py", "server.py"], "cwd": "/w", "env": {}, "default_unit": "indextts25",
           "units": [{"kind": "indextts25", "footprint": {"vram_bytes": 6e9},
                      "attributes": {"class": "speech", "task": "text_to_speech"}}]}
    f = tmp_path / "facade.json"
    f.write_text(json.dumps(cfg))
    cat, sent = UnitCatalog(), []

    class Resp:
        def __init__(self, body):
            self.body = body

        def read(self):
            return json.dumps(self.body).encode()

    def urlopen(req, timeout=None):
        decl = json.loads(req.data)
        sent.append(decl)
        return Resp(cat.declare(decl))
    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    unit_catalog.main(["--import", str(f), "--host", "xc", "--node-host", "100.64.0.18"])
    assert sent[0]["node"] == "http://100.64.0.18:8224/livestack" and sent[0]["host"] == "xc"
    files = host_files(cat.view(), "xc")
    assert list(files) == ["node-8224.json"]
    assert files["node-8224.json"]["worker_port"] == 28224


def test_a_redeclared_recipe_regenerates_while_the_node_still_reports_the_old_one():
    """xc-tower 2026-12-04: drama3 re-declared on both cards; the running node kept reporting
    its one-card config every few seconds and host_files regenerated that."""
    from livestack_node.catalog_node import host_files
    from livestack_node.planner import Unit
    from livestack_node.unit_catalog import UnitCatalog
    clock = [100.0]
    cat = UnitCatalog(clock=lambda: clock[0])
    old = {"argv": ["py"], "worker_port": 28227, "port": 8227, "device_id": "x/a46c4c2e"}
    new = {"argv": ["py"], "worker_port": 28227, "port": 8227, "device_candidates": "auto"}
    unit = Unit("drama3", {"vram_bytes": 1}, attributes={"class": "speech"})
    node = "http://100.64.0.18:8227/livestack"
    cat.observe([("drama3", unit, "x", node, old)])
    cat.declare({"names": ["drama3"], "attributes": {"class": "speech"}, "host": "x",
                 "node": node, "launch": new})
    clock[0] = 200.0
    cat.observe([("drama3", unit, "x", node, old)])          # still running the old file
    assert host_files(cat.view(), "x")["node-8227.json"]["device_candidates"] == "auto"


def test_a_second_harmony_llm_node_on_a_host_gets_its_own_unit_file():
    from livestack_node.catalog_node import host_files
    from livestack_node.unit_catalog import UnitCatalog, declarations_from_llm_units
    a = [{"name": "flash_next", "model": "m", "port": 8191, "footprint_gb": 22, "attributes": {"class": "llm"}}]
    b = [{"name": "flash_next", "model": "m", "port": 8181, "footprint_gb": 22, "attributes": {"class": "llm"}}]
    cat = UnitCatalog()
    for rows, node in ((a, "http://x:8188/livestack"), (b, "http://x:8178/livestack")):
        for d in declarations_from_llm_units(rows, "x", node):
            cat.declare(d)
    files = host_files(cat.view(), "x")
    assert files == {"llm-units.json": a, "llm-units-8178.json": b}


def test_a_retired_unit_leaves_the_catalog_and_its_unit_file_is_not_generated(tmp_path):
    # 2026-12-04: the Real-ESRGAN upscaler on xc-tower-ubuntu had no callers; its declared row
    # kept regenerating node-8218.json until it could be retired.
    import pytest
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from livestack_node import hostd
    from livestack_node.catalog_node import host_files
    from livestack_node.unit_catalog import declaration_from_config
    from test_hostd_admit_wait import _Broker
    b = _Broker(grant_after=0)
    b.host_id, b.link_peers, b.link_ms = "xc", [], {}
    b.catalog = UnitCatalog(tmp_path / "catalog.json")
    c = TestClient(hostd.build_app(b))
    cfg = {"host_id": "xc", "node_id": "xc:8218", "kind": "imagegen", "port": 8218, "worker_port": 28218,
           "argv": ["py", "-m", "w"], "cwd": "/w", "env": {}, "default_unit": "up",
           "units": [{"kind": "up", "footprint": {"vram_bytes": 6e8},
                      "attributes": {"class": "imagegen", "task": "upscale"}}]}
    decl = {**declaration_from_config(cfg)[0], "host": "xc", "node": "http://xc:8218/livestack"}
    uid = c.post("/harmony/units", json=decl).json()["unit_id"]
    assert host_files(b.catalog.view(), "xc")
    assert c.delete(f"/harmony/units/{uid}").json() == {"retired": uid}
    assert c.get("/harmony/units").json()["units"] == []
    assert not host_files(b.catalog.view(), "xc")
    assert UnitCatalog(tmp_path / "catalog.json").rows == {}         # persisted
    assert c.delete(f"/harmony/units/{uid}").status_code == 404


def test_generation_refuses_a_unit_declared_exclusive_on_one_node_and_not_another():
    # xc-tower-ubuntu 2026-12-04: flash_next's exclusive_device was removed from GPU0's node but
    # not GPU1's; the broker's merge kept it exclusive and a 0.6 GB load evicted it.
    import pytest
    from livestack_node.catalog_node import CatalogConflict, host_files
    from livestack_node.unit_catalog import declarations_from_llm_units
    flash = {"name": "flash_next", "engine": "strata", "footprint_gb": 22,
             "attributes": {"class": "llm", "model": "q"}}
    cat = UnitCatalog()
    for port, row in ((8188, {**flash, "exclusive_device": True}), (8178, flash)):
        for d in declarations_from_llm_units([row], "xc", f"http://xc:{port}/livestack"):
            cat.declare(d)
    with pytest.raises(CatalogConflict) as e:
        host_files(cat.view(), "xc")
    assert "flash_next" in str(e.value) and "llm-units.json" in str(e.value) and "llm-units-8178.json" in str(e.value)
    agreed = UnitCatalog()
    for port in (8188, 8178):
        for d in declarations_from_llm_units([flash], "xc", f"http://xc:{port}/livestack"):
            agreed.declare(d)
    assert set(host_files(agreed.view(), "xc")) == {"llm-units.json", "llm-units-8178.json"}


def test_a_retired_unit_stays_retired_once_its_node_stops_reporting():
    """2026-12-19: GLM-OCR was stopped and its row retired on zz-whitby, but the stopped
    node stayed in the roster (no prune by default) and its last report re-listed the row
    every cycle, so hostd's weight healer fetched 13 GB of retired weights back."""
    now = [1000.0]
    unit = Unit("recognize_glm_ocr", {"vram_bytes": 6 * GB},
                attributes={"class": "perception", "model": "zai-org/GLM-OCR"})
    peer = FakePeer("h", "h/gpu0", unit)
    broker = HostBroker([Device("h/gpu0", "h", {"vram_bytes": 24 * GB})], [peer],
                        clock=lambda: now[0])
    broker.catalog = UnitCatalog()
    broker.plan_and_apply([])
    (row,) = broker.catalog.view()

    def refused():
        raise OSError("connection refused")
    peer.units = refused                          # the node is stopped
    now[0] += 120                                 # well past suspect_after_s
    broker.plan_and_apply([])
    assert broker.catalog.retire(row["unit_id"])
    now[0] += 31                                  # the next suspect probe, which fails again
    broker.plan_and_apply([])
    assert broker.catalog.view() == []
    assert ("recognize_glm_ocr", peer_key(peer)) in broker.peer_units  # planning still remembers it


def test_one_node_leaves_a_unit_and_the_others_keep_serving_it(tmp_path):
    # 2026-12-22: a trial second qwen4_35b node on xc-tower-ubuntu shared its row with the live
    # one; the only removal took both.
    import pytest
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from livestack_node import hostd
    from test_hostd_admit_wait import _Broker
    b = _Broker(grant_after=0)
    b.host_id, b.link_peers, b.link_ms = "xc", [], {}
    b.catalog = UnitCatalog(tmp_path / "catalog.json")
    c = TestClient(hostd.build_app(b))
    live, trial = "http://xc:8188/livestack", "http://xc:8192/livestack"
    for node, args in ((live, "--live"), (trial, "--trial")):
        uid = c.post("/harmony/units", json={"names": ["q"], "attributes": {"class": "llm", "model": "q"},
                                             "host": "xc", "node": node, "launch": {"args": args}}).json()["unit_id"]
    assert c.delete(f"/harmony/units/{uid}", params={"node": "http://xc:9/livestack"}).status_code == 404
    assert c.delete(f"/harmony/units/{uid}", params={"node": trial}).json() == {"retired": uid, "node": trial}
    row = UnitCatalog(tmp_path / "catalog.json").rows[uid]             # persisted
    assert [v["node"] for v in row["served_by"].values()] == [live]
    assert row["declared"]["launch"] == {"args": "--live"}             # the recipe of a node that is left
