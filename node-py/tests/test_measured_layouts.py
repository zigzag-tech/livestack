"""Planning with footprints measured per card layout, and gating a load's commit on host
RAM once the unit's figure is a measured resident peak (no swap)."""
from livestack_node.hostbroker import HostBroker
from livestack_node.planner import (Defer, Device, Grant, Load, Placement, Request, Unit,
                                    WorldState, plan, _admission_need)

from test_reservation_ledger import Node

GB = 1e9
A = Device("a", "h", {"vram_bytes": 25.77 * GB}, reserved={"vram_bytes": 2 * GB})
B = Device("b", "h", {"vram_bytes": 25.77 * GB}, reserved={"vram_bytes": 2 * GB})


def flux(**kw):
    return Unit("flux", {"vram_bytes": 40.2 * GB}, priority=30, max_devices=2,
                per_device_min={"vram_bytes": 6 * GB}, **kw)


def test_each_layout_is_planned_with_its_own_measured_figure():
    u = flux(footprint_by_cards={2: {"vram_bytes": 43 * GB}})
    assert _admission_need(u, 2)["vram_bytes"] == 43 * GB
    assert _admission_need(u, 1)["vram_bytes"] == 40.2 * GB      # unmeasured: the footprint
    p = plan(WorldState(devices=(A, B), units={"flux": u}, now=1.0,
                        requests=(Request("r", "flux", created_at=1.0),)))
    load = p.of(Load)[0]
    assert sum(s["vram_bytes"] for s in load.shares.values()) == 43 * GB


def test_a_layout_measured_too_big_for_one_card_is_never_placed_on_one():
    # Measured above what the card holds. (A one-card figure under the capacity is a
    # measured footprint, activation inside, and charges no reserve: planner `reserve`.)
    small = Unit("s", {"vram_bytes": 20 * GB}, priority=30, max_devices=2,
                 per_device_min={"vram_bytes": 6 * GB},
                 footprint_by_cards={1: {"vram_bytes": 26.0 * GB}})
    p = plan(WorldState(devices=(A,), units={"s": small}, now=1.0,
                        requests=(Request("r", "s", created_at=1.0),)))
    assert not p.of(Grant) and p.of(Defer)


def test_a_commit_waits_on_host_ram_only_for_a_measured_resident_figure():
    for measured, expect_warm in ((True, False), (False, True)):
        u = Unit("img", {"vram_bytes": 10 * GB, "ram_bytes": 30 * GB}, priority=30,
                 host_ram_measured=measured)
        node = Node("h", "a", u, free={"a": 25 * GB})
        node.report = lambda: {"host_mem": {"available_bytes": 20 * GB}}
        broker = HostBroker([A], [node], clock=lambda: 1.0)
        broker.host_id = "h"
        broker.commit_wait_s, broker.commit_poll_s = 0.05, 0.01
        real = broker.snapshot

        def roomy(*a, **k):                    # the plan saw room; the commit reads the host
            w = real(*a, **k)
            from dataclasses import replace
            return replace(w, hosts={"h": {"ram_bytes": 60 * GB}})
        broker.snapshot = roomy
        p = broker.plan_and_apply([Request("r", "img", created_at=1.0)])
        warmed = any(c[0] == "warm" for c in node.calls)
        assert warmed is expect_warm, (measured, p.actions)
