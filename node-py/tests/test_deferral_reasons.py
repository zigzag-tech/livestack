"""A deferral says what actually holds the unit in the way: an arriving load, a queued
batch, an idle unit kept for its reload, or the residency floor. On 2026-12-02 every one
of them read "residency floor ... (min_residency_s)", including a FLUX load 198 s into
loading behind a 60 s floor."""
from livestack_node.planner import (Defer, Device, Placement, PlannerPolicy, Request, Unit,
                                    WorldState, plan)

GB = 1e9
CARD = Device("gpu1", "h", {"vram_bytes": 24 * GB})
OLD = Unit("old", {"vram_bytes": 20 * GB}, priority=30, min_residency_s=60.0, serve_grace_s=60.0)
NEW = Unit("new", {"vram_bytes": 20 * GB}, priority=10)


def reason(placement, now=1100.0, **world):
    p = plan(WorldState(devices=(CARD,), units={"old": OLD, "new": NEW}, placements=(placement,),
                        now=now, requests=(Request("r", "new", created_at=now, wait_budget_s=900.0),),
                        **world), PlannerPolicy())
    (d,) = p.of(Defer)
    return d.reason


def test_an_arriving_load_is_named_as_loading():
    why = reason(Placement("old", "gpu1", loaded_at=902.0, loading=True, served=False))
    assert "old is still loading (198s since it was dispatched)" in why
    assert "min_residency_s" not in why


def test_a_queued_batch_is_named_as_a_batch():
    why = reason(Placement("old", "gpu1", loaded_at=1000.0, served=True, last_busy_at=1099.0, queued=3))
    assert "3 request(s) queued" in why and "batch" in why


def test_an_idle_unit_kept_for_its_reload_says_so():
    why = reason(Placement("old", "gpu1", loaded_at=500.0, served=True, last_busy_at=1000.0),
                 load_s={"old": 550.0})
    assert "served 100s ago" in why and "550s reload" in why


def test_the_floor_is_still_the_floor():
    why = reason(Placement("old", "gpu1", loaded_at=1080.0, served=True))
    assert why.startswith("residency floor: old loaded 20s ago is protected for 60s")
