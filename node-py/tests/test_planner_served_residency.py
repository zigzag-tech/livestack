"""A load is protected until it has served and then a grace period, whatever the
priority, unless the request that wants the room would otherwise wait past its own
budget. xc-tower-ubuntu GPU1, 2026-12-02 05:16: flash_next (critic, 22 GB) finished
a 57 s load at 05:16:03 and was evicted at 05:16:05 for a 19 GB TTS unit at higher
priority, before serving anything; the two swapped every minute of a story run."""
from livestack_node.planner import (
    Defer, Device, Evict, Grant, Load, Placement, PlannerPolicy, Request, Unit, WorldState, plan,
)

G = 1.0
CARD = Device("gpu1", "h", {"vram_bytes": 24 * G})
FLASH = Unit("flash_next", {"vram_bytes": 22 * G}, priority=110, min_residency_s=15.0,
             serve_grace_s=60.0, reload_cost=60.0)
TTS = Unit("drama3", {"vram_bytes": 19 * G}, priority=25, min_residency_s=15.0,
           serve_grace_s=60.0, reload_cost=60.0)
UNITS = {"flash_next": FLASH, "drama3": TTS}


def world(placement, now, budget=None):
    return WorldState(devices=(CARD,), units=UNITS, placements=(placement,), now=now,
                      requests=(Request("tts-1", "drama3", created_at=now, wait_budget_s=budget),))


def evicts_flash(p):
    return [e.kind for e in p.of(Evict)] == ["flash_next"]


def test_the_0516_case_a_fresh_load_that_has_not_served_is_not_evicted():
    # Ready at t=1000 (first seen resident), not yet served; the TTS request 2 s later.
    fresh = Placement("flash_next", "gpu1", loaded_at=1000.0, served=False)
    p = plan(world(fresh, 1002.0, budget=300.0))
    assert not evicts_flash(p) and [d.request_id for d in p.of(Defer)] == ["tts-1"]


def test_after_it_has_served_it_keeps_the_grace_period_then_yields():
    served = Placement("flash_next", "gpu1", loaded_at=1000.0, served=True, last_busy_at=1030.0)
    assert not evicts_flash(plan(world(served, 1060.0, budget=300.0)))       # 30 s into grace
    p = plan(world(served, 1091.0, budget=300.0))                            # grace over
    assert evicts_flash(p) and [g.request_id for g in p.of(Grant)] == ["tts-1"]


def test_a_request_that_would_wait_past_its_budget_may_still_evict():
    fresh = Placement("flash_next", "gpu1", loaded_at=1000.0, served=False)
    # Unserved: expected to serve soon and then hold its 60 s grace; a 30 s budget
    # cannot wait that long, a 300 s one can (the 05:16 case above).
    assert evicts_flash(plan(world(fresh, 1002.0, budget=30.0)))
    # In grace (to 1090), a budget of 120 s can wait: no eviction.
    served = Placement("flash_next", "gpu1", loaded_at=1000.0, served=True, last_busy_at=1030.0)
    assert not evicts_flash(plan(world(served, 1060.0, budget=120.0)))
    assert evicts_flash(plan(world(served, 1060.0, budget=10.0)))


def test_an_unserved_load_is_protected_only_up_to_the_cap():
    fresh = Placement("flash_next", "gpu1", loaded_at=1000.0, served=False)
    pol = PlannerPolicy(unserved_protect_s=120.0)
    assert not evicts_flash(plan(world(fresh, 1100.0, budget=600.0), pol))
    assert evicts_flash(plan(world(fresh, 1121.0, budget=600.0), pol))


def test_a_placement_without_lifecycle_fields_keeps_the_old_floor():
    old = Placement("flash_next", "gpu1", loaded_at=1000.0)       # served=True, never busy
    assert not evicts_flash(plan(world(old, 1010.0)))             # inside min_residency_s
    assert evicts_flash(plan(world(old, 1016.0)))


def test_the_broker_stamps_a_reported_load_with_when_it_turned_up():
    # A node reports no load time (loaded_at 0.0 read as "long ago", so the floor
    # never held). The broker stamps when the unit first appeared, and whether it
    # has served since; a unit present at its first look keeps the old floor.
    from livestack_node.hostbroker import HostBroker
    from test_hostbroker import FakePeer

    clock = {"t": 1000.0}
    flash = FakePeer("h", "gpu1", FLASH, resident=False)
    tts = FakePeer("h", "gpu1", TTS, resident=False)
    broker = HostBroker([CARD], [flash, tts], clock=lambda: clock["t"])
    broker.plan_and_apply([])                        # first look: nothing resident
    flash._resident = True                           # flash_next finishes loading
    clock["t"] = 1001.0
    broker.plan_and_apply([])
    clock["t"] = 1003.0                              # 05:16:05: TTS wants the card
    broker.plan_and_apply([Request("tts-1", "drama3", created_at=1003.0, wait_budget_s=300.0)])
    assert ("evict", "flash_next") not in flash.calls
    flash._busy = True                               # it serves the critic call
    clock["t"] = 1010.0
    broker.plan_and_apply([])
    flash._busy = False
    clock["t"] = 1060.0                              # inside 60 s grace after last busy
    broker.plan_and_apply([Request("tts-2", "drama3", created_at=1060.0, wait_budget_s=300.0)])
    assert ("evict", "flash_next") not in flash.calls
    clock["t"] = 1075.0                              # grace over: it yields
    broker.plan_and_apply([Request("tts-3", "drama3", created_at=1075.0, wait_budget_s=300.0)])
    assert ("evict", "flash_next") in flash.calls
