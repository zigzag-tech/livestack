"""Capacity adverts (fleet placement increment 2): read-only, from the last plan's
snapshot, with the ledger's view of each card."""
import pytest

from livestack_node.hostbroker import HostBroker
from livestack_node.planner import Device, Unit

from test_hostbroker import FakePeer

GB = 1e9


def test_an_advert_says_what_each_card_holds_and_has_free_and_places_nothing():
    unit = Unit("llm", {"vram_bytes": 20 * GB}, priority=30, engine="vllm",
                attributes={"class": "llm"})
    peer = FakePeer("h", "h/gpu0", unit, resident=True)
    broker = HostBroker([Device("h/gpu0", "h", {"vram_bytes": 24 * GB},
                                reserved={"vram_bytes": 1 * GB})], [peer], clock=lambda: 5.0)
    broker.host_id = "h"
    assert broker.capacity_advert()["cards"] == []            # no plan yet: nothing claimed
    broker.plan_and_apply([])
    ad = broker.capacity_advert()
    (card,) = ad["cards"]
    assert card["placed"]["vram_bytes"] == 20 * GB and card["free"]["vram_bytes"] == 3 * GB
    assert card["residents"] == ["llm"] and ad["engines"] == ["vllm"] and ad["as_of"] == 5.0
    assert peer.calls == []


def test_the_fleet_advert_merges_linked_hosts(monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from livestack_node import hostd
    from test_hostd_admit_wait import _Broker

    b = _Broker(grant_after=0)
    b.host_id = "a"
    b.capacity_advert = lambda: {"host": "a", "cards": []}
    b.link_peers = ["b=http://b:8799", "c=http://c:8799"]

    def fake(url, timeout=5):
        if "//b:" in url:
            return {"host": "b", "cards": [{"device": "b/0"}]}
        raise OSError("down")
    monkeypatch.setattr(hostd, "_http_json", fake)
    doc = TestClient(hostd.build_app(b)).get("/yakgrid/capacity?scope=fleet").json()
    assert [a["host"] for a in doc["adverts"]] == ["a", "b"] and doc["unreachable"][0]["host"] == "c"


def test_advert_reports_busy_residents_for_exclusive_planning():
    unit = Unit("llm", {"vram_bytes": 12 * GB}, priority=30)
    peer = FakePeer("h", "h/0", unit, resident=True, busy=True)
    broker = HostBroker([Device("h/0", "h", {"vram_bytes": 32 * GB})], [peer])
    broker.host_id = "h"
    broker.plan_and_apply([])
    assert broker.capacity_advert()["cards"][0]["busy_residents"] == ["llm"]
    peer._busy = False
    broker.plan_and_apply([])
    assert broker.capacity_advert()["cards"][0]["busy_residents"] == []
    assert not peer.calls
