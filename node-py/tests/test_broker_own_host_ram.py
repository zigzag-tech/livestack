"""A host broker reads its own host's RAM when no node on the host reports it.

zz-whitby 2026-12-02: its harmony-llm reports no `host_mem`, so a broker upgrade
called the host unmeasured and refused inkling_mini (12 GB `ram_bytes`) outright."""
from livestack_node import meters
from livestack_node.hostbroker import HostBroker
from livestack_node.planner import Device, Grant, Request, Unit

from test_hostbroker import FakePeer

GB = 1e9


def test_the_broker_measures_its_own_host_when_no_node_does(monkeypatch):
    monkeypatch.setattr(meters, "host_mem", lambda *a, **k: {"available_bytes": 40 * GB})
    unit = Unit("llm", {"vram_bytes": 20 * GB, "ram_bytes": 12 * GB}, priority=30)
    broker = HostBroker([Device("h/gpu0", "h", {"vram_bytes": 25 * GB})],
                        [FakePeer("h", "h/gpu0", unit)], clock=lambda: 100.0)
    broker.host_id = "h"
    w = broker.snapshot([])
    assert w.hosts["h"]["ram_bytes"] > 30 * GB
    p = broker.plan_and_apply([Request("r", "llm", created_at=100.0)])
    assert [g.request_id for g in p.of(Grant)] == ["r"]


def test_an_observe_only_broker_does_not_speak_for_a_host_it_is_not_on(monkeypatch):
    monkeypatch.setattr(meters, "host_mem", lambda *a, **k: {"available_bytes": 40 * GB})
    unit = Unit("llm", {"vram_bytes": 20 * GB, "ram_bytes": 12 * GB}, priority=30)
    broker = HostBroker([Device("h/gpu0", "h", {"vram_bytes": 25 * GB})],
                        [FakePeer("h", "h/gpu0", unit)], clock=lambda: 100.0, dispatch=False)
    broker.host_id = "h"
    assert "h" not in broker.snapshot([]).hosts
