"""The device reserve is not charged on top of a measured footprint.

`Device.reserved` covers activation memory that declared, weights-only
footprints omit. A footprint the engine measured already contains it. On
node-a (2026-09-28) the 27B's card measures 25.30e9 B with the default
2 GB reserve; the engine measured 25.24e9 B held and 24.61e9 B minimum. Charging
the reserve on top made the unit unplaceable on its own card, and a resident
one would have been shed by step 0 (`free` < 0).
Numbers are the production ones from HARMONY.md, "Unit composition"."""
from livestack_node.hostbroker import RestPeer
from livestack_node.planner import (Defer, Device, Evict, Grant, Load, Placement, Request,
                                    Residency, Unit, WorldState, plan)

CARD = 25_296_044_032
RESERVE = 2_000_000_000
HELD, MIN = 25_243_670_282, 24_614_586_656
DEV = "node-a/a46c4c2e"


def llm(source="vllm-startup", admission=True):
    return Unit("llm_general", {"vram_bytes": HELD}, priority=30, residency=Residency.UNPINNED,
                footprint_source=source,
                admission_footprint={"vram_bytes": MIN} if admission else {})


def world(units, placements=(), requests=()):
    return WorldState(devices=(Device(DEV, "node-a", capacity={"vram_bytes": CARD},
                                      reserved={"vram_bytes": RESERVE}),),
                      units={u.kind: u for u in units}, placements=tuple(placements),
                      requests=tuple(requests), now=10_000.0)


OTHER = "node-a/4bac2869"


def busy_world(llm_unit):
    """Production's shape: the 27B alone on its card, and a request pending
    for an unrelated unit on the OTHER card. A pending request lifts the
    sole-tenant guard, so step 0 then sheds any device whose free is < 0."""
    tts = Unit("tts", {"vram_bytes": 4_000_000_000}, priority=40, servable_on=frozenset({OTHER}))
    return WorldState(
        devices=(Device(DEV, "h", capacity={"vram_bytes": CARD}, reserved={"vram_bytes": RESERVE}),
                 Device(OTHER, "h", capacity={"vram_bytes": CARD}, reserved={"vram_bytes": RESERVE})),
        units={"llm_general": llm_unit, "tts": tts},
        placements=(Placement("llm_general", DEV, loaded_at=0),),
        requests=(Request("r1", "tts", created_at=0),), now=10_000.0)


def test_a_resident_measured_unit_is_not_shed():
    p = plan(busy_world(llm()))
    assert not p.of(Evict), p.summary()
    assert p.of(Grant)                  # the unrelated request is still served


def test_negative_control_the_double_count_sheds_it():
    # The same number, labelled declared, still charges the reserve. A request
    # on another device must not empty this device merely because the static
    # accounting is over budget. Admission on the requested device still works.
    p = plan(busy_world(llm(source="declared", admission=False)))
    assert not p.of(Evict), p.summary()


def test_a_measured_unit_is_admitted_onto_its_empty_card():
    p = plan(world([llm()], requests=[Request("r1", "llm_general", created_at=0)]))
    assert p.of(Load) and p.of(Grant), p.summary()


def test_negative_control_declared_at_the_same_size_is_refused():
    p = plan(world([llm(source="declared", admission=False)],
                   requests=[Request("r1", "llm_general", created_at=0)]))
    assert not p.of(Grant) and p.of(Defer)


def test_one_declared_tenant_brings_the_reserve_back():
    embed = Unit("embed", {"vram_bytes": 500_000_000}, priority=50, residency=Residency.HARD_PIN,
                 footprint_source="declared")
    p = plan(world([llm(), embed], [Placement("embed", DEV, loaded_at=0)],
                   [Request("r1", "llm_general", created_at=0)]))
    # 25.30e9 - 2e9 reserve - 0.5e9 embed < 24.61e9: the reserve protects the
    # embedder's unmodelled activation, so the 27B does not fit beside it.
    assert not p.of(Grant)


class _Peer(RestPeer):
    def __init__(self, units, capacity=CARD):
        super().__init__("http://node/livestack")
        self._payload = {"host_id": "h", "device_id": DEV, "units": units,
                         "device_mem": {"capacity": {"vram_bytes": capacity},
                                        "free": {"vram_bytes": 1}}}

    def _http(self, url, body=None, timeout=5, headers=None):
        return self._payload


def _residence(**over):
    u = {"kind": "llm_general", "footprint": {"vram_bytes": 22_548_578_304}, "residency": 2,
         "resident": True, "busy": False, "footprint_source": "declared",
         "measured": {"footprint": HELD, "min_footprint": MIN, "source": "vllm-startup"}}
    u.update(over)
    return u


def test_rest_peer_adopts_the_measurement_for_residence_and_admission():
    u = _Peer([_residence()]).units()["llm_general"]
    assert u.footprint == {"vram_bytes": float(HELD)}
    assert u.admission_footprint == {"vram_bytes": float(MIN)}
    assert u.footprint_source == "vllm-startup" and u.activation_headroom == {}


def test_rest_peer_keeps_the_prior_when_the_report_did_not_parse():
    u = _Peer([_residence(measured={"measured": "unknown", "unmatched": ["kv_cache_size"]})]).units()["llm_general"]
    assert u.footprint == {"vram_bytes": 22_548_578_304}
    assert u.admission_footprint == {} and u.footprint_source == "declared"


# xc-tower-ubuntu 2026-12-04 23:18 EST: card 0 held flash_next (measured 23.54e9 B,
# strata-startup) with 1.44e9 B measured free; a Real-ESRGAN upscale arrived, declared
# at 0.6e9 B. The whole 2 GB reserve came back with it, the newcomer "did not fit", and
# flash_next (the critic for four story runs) was evicted: a 50 s reload for 0.36 GB.
CARD0, FLASH, FREE0 = 25_769_803_776, 23_542_628_352, 1_444_937_728
GPU0 = "xc-tower-ubuntu/4bac2869"


def tower(upscale, measured_free=FREE0):
    flash = Unit("flash_next", {"vram_bytes": FLASH}, priority=110, residency=Residency.UNPINNED,
                 footprint_source="strata-startup")
    return WorldState(
        devices=(Device(GPU0, "xc-tower-ubuntu", capacity={"vram_bytes": CARD0},
                        reserved={"vram_bytes": RESERVE}),),
        units={"flash_next": flash, "upscale_realesrgan": upscale},
        placements=(Placement("flash_next", GPU0, loaded_at=0),),
        requests=(Request("r1", "upscale_realesrgan", created_at=9_990.0),),
        measured_free={GPU0: {"vram_bytes": measured_free}}, now=10_000.0)


def upscaler(**kw):
    return Unit("upscale_realesrgan", {"vram_bytes": 600_000_000}, priority=30,
                residency=Residency.UNPINNED, footprint_source="declared", **kw)


def test_a_small_declared_unit_with_measured_room_evicts_nothing():
    p = plan(tower(upscaler()))
    assert not p.of(Evict), p.summary()
    assert [g.device_id for g in p.of(Grant)] == [GPU0]


def test_a_unit_measured_for_its_layout_charges_no_reserve():
    p = plan(tower(upscaler(footprint_by_cards={1: {"vram_bytes": 364_904_448}})))
    assert not p.of(Evict), p.summary()
    assert p.of(Grant)


def test_negative_control_without_the_room_it_still_makes_room():
    # The same newcomer on a card whose measured free shows foreign memory taking the
    # slack: the room is not there, so the planner still frees it.
    p = plan(tower(upscaler(), measured_free=300_000_000))
    assert [e.kind for e in p.of(Evict)] == ["flash_next"], p.summary()


def test_a_figure_for_another_layout_does_not_count_as_measured():
    # FLUX measured split over 2 cards is still declared on 1: the reserve stays.
    u = upscaler(footprint_by_cards={2: {"vram_bytes": 300_000_000}})
    from livestack_node.planner import _measured
    assert not _measured(u, 1) and _measured(u, 2)


# xc-tower-ubuntu 2026-12-05 20:15 EST: flash_next is served by two nodes, the card-0 one
# (resident, measured at startup) and the card-1 one (never loaded there, declared at
# 22 GiB). aggregate_units folds them to "declared+strata-startup", in no
# MEASURED_SOURCES, so the 2 GB reserve came back on card 0: with the OCR unit measured
# at 0.53 GB and 1.49e9 B measured free, flash_next was preempted after its 180 s floor.
GPU1 = "xc-tower-ubuntu/a46c4c2e"
FLASH_DECLARED, FREE_OCR = 23_622_320_128, 1_493_172_224


def two_node_tower(card0_source="strata-startup"):
    from livestack_node.hostbroker import aggregate_units
    def flash(source):
        return Unit("flash_next", {"vram_bytes": FLASH_DECLARED}, priority=110,
                    residency=Residency.UNPINNED, footprint_source=source,
                    min_residency_s=180.0)
    units = aggregate_units({("flash_next", "n0"): flash(card0_source),
                             ("flash_next", "n1"): flash("declared")},
                            peer_devices={"n0": GPU0, "n1": GPU1})
    ocr = Unit("perceive_paddleocr_v6_medium", {"vram_bytes": 3_221_225_472}, priority=30,
               residency=Residency.UNPINNED, footprint_source="declared",
               footprint_by_cards={1: {"vram_bytes": 534_773_760}},
               servable_on=frozenset({GPU0}))
    return WorldState(
        devices=(Device(GPU0, "xc-tower-ubuntu", capacity={"vram_bytes": CARD0},
                        reserved={"vram_bytes": RESERVE}),),
        units={**units, ocr.kind: ocr},
        placements=(Placement("flash_next", GPU0, loaded_at=0),),
        requests=(Request("r1", ocr.kind, created_at=9_990.0, priority=0),),
        measured_free={GPU0: {"vram_bytes": FREE_OCR}}, now=10_000.0), units["flash_next"]


def test_a_peer_measured_on_its_card_keeps_the_waiver_through_the_fold():
    world_, flash = two_node_tower()
    assert flash.footprint_source == "declared+strata-startup"
    assert flash.measured_on == frozenset({GPU0})
    p = plan(world_)
    assert not p.of(Evict), p.summary()
    assert [g.device_id for g in p.of(Grant)] == [GPU0]


def test_negative_control_two_declared_peers_still_charge_the_reserve():
    world_, flash = two_node_tower(card0_source="declared")
    assert flash.measured_on == frozenset()
    p = plan(world_)
    assert [e.kind for e in p.of(Evict)] == ["flash_next"], p.summary()


def test_measured_on_survives_a_snapshot_round_trip():
    from livestack_node.snapshots import world_from_json, world_to_json
    world_, _ = two_node_tower()
    back, _ = world_from_json(world_to_json(world_))
    assert back.units["flash_next"].measured_on == frozenset({GPU0})


def test_a_resident_measured_small_unit_is_charged_its_measurement():
    # xc-tower-ubuntu 2026-12-05 21:58: the OCR unit was admitted beside flash_next on its
    # measured 0.46 GB, then charged its 3.22 GB declaration once resident; the card read
    # 1.07 GB over budget and flash_next was shed.
    world_, _ = two_node_tower()
    ocr = world_.units["perceive_paddleocr_v6_medium"]
    from dataclasses import replace
    ocr = replace(ocr, footprint_by_cards={1: {"vram_bytes": 455_081_984}})
    w = replace(world_, units={**world_.units, ocr.kind: ocr}, requests=(),
                placements=(Placement("flash_next", GPU0, loaded_at=0),
                            Placement(ocr.kind, GPU0, loaded_at=0)),
                measured_free={GPU0: {"vram_bytes": 1_032_847_360}})
    p = plan(w)
    assert not p.of(Evict), p.summary()


def test_negative_control_a_declared_small_unit_still_charges_its_declaration():
    world_, _ = two_node_tower()
    from dataclasses import replace
    ocr = replace(world_.units["perceive_paddleocr_v6_medium"], footprint_by_cards={})
    w = replace(world_, units={**world_.units, ocr.kind: ocr}, requests=(),
                placements=(Placement("flash_next", GPU0, loaded_at=0),
                            Placement(ocr.kind, GPU0, loaded_at=0)),
                measured_free={GPU0: {"vram_bytes": 1_032_847_360}})
    p = plan(w)
    assert p.of(Evict), p.summary()
