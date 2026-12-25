"""A unit bigger than any one card, split across several cards of one host.

The planner chooses the cards and each one's share; nothing names a card. The
2026-11 FLUX incidents are the cases that matter: the second card has to be
charged (so others see it full) and evictable (so speech can take it back)."""
from livestack_node.planner import (
    Device, Unit, Placement, Request, WorldState, Residency, plan, Load, Evict, Grant, Defer,
)


def gpu(id, host="tower", cap=24):
    return Device(id=id, host_id=host, capacity={"vram": cap})


def flux(**kw):
    return Unit("flux", {"vram": 36}, priority=30, reload_cost=120, max_devices=2,
                per_device_min={"vram": 4}, min_residency_s=60, **kw)


def asr():
    return Unit("asr", {"vram": 6}, priority=10, reload_cost=8, min_residency_s=15)


def tts():
    return Unit("tts", {"vram": 19}, priority=20, reload_cost=30, min_residency_s=15)


def two_cards():
    return (gpu("tower/a"), gpu("tower/b"))


def test_a_unit_bigger_than_a_card_is_split_over_two_and_granted_both():
    w = WorldState(devices=two_cards(), units={"flux": flux()},
                   requests=(Request("r1", "flux"),), now=100)
    p = plan(w)
    [load] = p.of(Load)
    assert sorted(load.devices) == ["tower/a", "tower/b"]
    assert load.device_id == load.devices[0]
    assert sum(s["vram"] for s in load.shares.values()) == 36
    assert all(s["vram"] >= 4 for s in load.shares.values())
    [grant] = p.of(Grant)
    assert grant.devices == load.devices and set(grant.budgets) == set(load.devices)


def test_a_unit_that_fits_one_card_is_not_split():
    small = Unit("flux", {"vram": 20}, priority=30, max_devices=2)
    w = WorldState(devices=two_cards(), units={"flux": small},
                   requests=(Request("r1", "flux"),), now=100)
    [load] = plan(w).of(Load)
    assert load.devices == ()


def test_a_unit_without_max_devices_is_never_split():
    big = Unit("flux", {"vram": 36}, priority=30)
    w = WorldState(devices=two_cards(), units={"flux": big},
                   requests=(Request("r1", "flux"),), now=100)
    p = plan(w)
    assert not p.of(Load) and p.of(Defer)


def test_cards_of_two_hosts_are_never_combined():
    w = WorldState(devices=(gpu("x/a", host="x"), gpu("y/a", host="y")), units={"flux": flux()},
                   requests=(Request("r1", "flux"),), now=100)
    p = plan(w)
    assert not p.of(Load) and p.of(Defer)


def test_a_resident_tenant_skews_the_shares():
    w = WorldState(devices=two_cards(), units={"flux": flux(), "asr": asr()},
                   placements=(Placement("asr", "tower/a", loaded_at=0, busy=True),),
                   requests=(Request("r1", "flux"),), now=100)
    [load] = plan(w).of(Load)
    assert load.shares["tower/a"]["vram"] <= 18 and load.shares["tower/b"]["vram"] <= 24
    assert load.devices[0] == "tower/b"           # the card with the most of it is primary


def test_each_card_is_charged_its_share_so_others_see_the_real_room():
    # flux split 18/18: an asr (6) fits beside it on either card, a tts (19) on neither.
    span = ("tower/a", "tower/b")
    rows = tuple(Placement("flux", d, loaded_at=0, busy=True, span=span, share={"vram": 18})
                 for d in span)
    w = WorldState(devices=two_cards(), units={"flux": flux(), "asr": asr(), "tts": tts()},
                   placements=rows,
                   requests=(Request("r1", "asr"), Request("r2", "tts")), now=100)
    p = plan(w)
    assert [g.kind for g in p.of(Grant)] == ["asr"]
    assert [d.request_id for d in p.of(Defer)] == ["r2"]
    assert not p.of(Evict)                         # a busy split copy is not a victim


def test_speech_evicts_an_idle_split_copy_from_both_cards_at_once():
    span = ("tower/a", "tower/b")
    rows = tuple(Placement("flux", d, loaded_at=0, span=span, share={"vram": 22})
                 for d in span)
    w = WorldState(devices=two_cards(), units={"flux": flux(), "tts": tts()},
                   placements=rows, requests=(Request("r1", "tts"),), now=1000)
    p = plan(w)
    [evict] = p.of(Evict)
    assert evict.kind == "flux" and sorted(evict.devices) == list(span)
    assert [g.kind for g in p.of(Grant)] == ["tts"]


def test_a_resident_split_copy_is_reused_on_its_own_cards():
    span = ("tower/b", "tower/a")
    rows = tuple(Placement("flux", d, loaded_at=0, span=span, share={"vram": 18})
                 for d in span)
    w = WorldState(devices=two_cards() + (gpu("tower/c"),), units={"flux": flux()},
                   placements=rows, requests=(Request("r1", "flux"),), now=100)
    p = plan(w)
    assert not p.of(Load)
    [grant] = p.of(Grant)
    assert grant.devices == span and grant.device_id == "tower/b"


def test_a_split_copy_counts_once_and_its_ram_once():
    span = ("tower/a", "tower/b")
    unit = Unit("flux", {"vram": 36, "ram_bytes": 50}, priority=30, max_devices=2,
                residency=Residency.SOFT_PIN)
    rows = tuple(Placement("flux", d, loaded_at=0, span=span, share={"vram": 18})
                 for d in span)
    w = WorldState(devices=two_cards(), units={"flux": unit}, placements=rows,
                   hosts={"tower": {"ram_bytes": 10}}, now=100)
    p = plan(w)
    assert not p.of(Load) and not p.of(Evict)      # no duplicate restore, no RAM shed


def test_a_draining_card_is_not_part_of_a_split():
    w = WorldState(devices=two_cards() + (gpu("tower/c"),), units={"flux": flux()},
                   device_leases={"tower/a": {"state": "draining"}},
                   requests=(Request("r1", "flux"),), now=100)
    [load] = plan(w).of(Load)
    assert sorted(load.devices) == ["tower/b", "tower/c"]


def test_an_idle_tenant_is_evicted_to_make_room_for_the_split():
    w = WorldState(devices=two_cards(), units={"flux": flux(), "tts": Unit(
                       "tts", {"vram": 19}, priority=40, reload_cost=30, min_residency_s=15)},
                   placements=(Placement("tts", "tower/a", loaded_at=0),),
                   requests=(Request("r1", "flux"),), now=1000)
    p = plan(w)
    assert [e.kind for e in p.of(Evict)] == ["tts"]
    [load] = p.of(Load)
    assert sorted(load.devices) == ["tower/a", "tower/b"]
