"""Over-budget pressure right after a load sheds that load (footprint_exceeded), never the
units already resident (zz-leaky 2026-12-03: a qwen TTS load holding more than it declared
made the broker evict inkling_mini, which was serving five histo stories)."""
from dataclasses import replace

import pytest

from livestack_node.planner import (Defer, Device, Evict, Grant, Load, Placement, PlannerPolicy,
                                    Request, Unit, WorldState, plan)

GB = 1e9


def world(measured_free_gb, qwen_age_s=20.0):
    dev = Device("leaky/g0", "leaky", capacity={"vram_bytes": 33.8 * GB}, reserved={"vram_bytes": 0.25 * GB})
    units = {"inkling_mini": Unit("inkling_mini", {"vram_bytes": 24 * GB}, priority=110, min_residency_s=0),
             "qwen": Unit("qwen", {"vram_bytes": 8.7 * GB}, priority=30, min_residency_s=0)}
    now = 1000.0
    return WorldState(devices=(dev,), units=units, now=now,
                      placements=(Placement("inkling_mini", "leaky/g0", loaded_at=now - 3600, served=True),
                                  Placement("qwen", "leaky/g0", loaded_at=now - qwen_age_s, served=True)),
                      measured_free={"leaky/g0": {"vram_bytes": measured_free_gb * GB}})


def test_the_unit_that_just_arrived_is_shed_not_the_resident_it_crowded():
    p = plan(world(-0.4), PlannerPolicy())
    ev = p.of(Evict)
    assert [(e.kind, e.caused_by) for e in ev] == [("qwen", "footprint_exceeded")]
    assert "footprint_exceeded" in ev[0].reason


def test_without_a_recent_arrival_pressure_is_relieved_as_before():
    p = plan(world(-0.4, qwen_age_s=3600 * 2), PlannerPolicy())
    assert all(e.caused_by != "footprint_exceeded" for e in p.of(Evict))


def test_no_pressure_sheds_nothing():
    assert plan(world(2.0), PlannerPolicy()).of(Evict) == []


def test_inside_its_residency_floor_the_arrival_stays_and_nothing_else_is_shed():
    w = world(-0.4)
    units = dict(w.units)
    units["qwen"] = replace(units["qwen"], min_residency_s=60)
    p = plan(replace(w, units=units), PlannerPolicy())
    assert p.of(Evict) == []


@pytest.mark.parametrize("state", [{"busy": True}, {"leases": 1}, {"loading": True, "served": False}])
def test_pressure_cannot_spend_an_active_arrivals_bytes(state):
    w = world(-0.4)
    prior, fresh = w.placements
    target = Unit("test", {"vram_bytes": 2 * GB}, priority=5000)
    w = replace(w, placements=(prior, replace(fresh, **state)), units={**w.units, "test": target},
                requests=(Request("r", "test"),))
    observed = plan(w)
    assert not observed.of(Evict)
    assert not observed.of(Grant)
    assert not observed.of(Load)
    assert [d.request_id for d in observed.of(Defer)] == ["r"]

def test_split_arrival_uses_busy_state_from_the_other_card():
    w = world(-0.4)
    prior, fresh = w.placements
    second = replace(w.devices[0], id="leaky/g1")
    span = (fresh.device_id, second.id)
    first = replace(fresh, span=span, share={"vram_bytes": 5 * GB})
    other = replace(fresh, span=span, device_id=second.id, busy=True, share={"vram_bytes": 3.7 * GB})
    w = replace(w, devices=(*w.devices, second), placements=(prior, first, other),
                units={**w.units, fresh.kind: replace(w.units[fresh.kind], max_devices=2)})
    assert not plan(w).of(Evict)
    idle = replace(w, placements=(prior, first, replace(other, busy=False)))
    assert [(ev.kind, ev.devices) for ev in plan(idle).of(Evict)] == [(fresh.kind, span)]
