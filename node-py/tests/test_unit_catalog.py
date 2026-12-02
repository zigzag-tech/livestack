"""The unit catalog (fleet placement increment 1): read-only, one row per unit by what it
IS, built from what nodes report and kept while a node is down."""
import pytest

from livestack_node.hostbroker import HostBroker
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
