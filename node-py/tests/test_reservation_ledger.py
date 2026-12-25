"""The reservation ledger and cost-aware eviction, on xc-tower-ubuntu's 2026-12-02.

* 08:01-08:15 EST: FLUX.2 depth granted 34.2 GB of room for a 36.4 GB transformer
  (the plan's split of a 38 GB declaration, less the worker's per-card margins) and
  refused ten minutes into the load; Flash-Next then evicted the retry 9.5 min in.
* 07:00: FLUX loaded onto a card other units still held (254 MiB free).
* 05:16: flash_next and a TTS unit took turns on GPU1, one swap per request.
"""
import threading

from livestack_node.hostbroker import HostBroker
from livestack_node.planner import (Defer, Device, Evict, Grant, Load, Placement, PlannerPolicy,
                                    Request, Unit, WorldState, plan)
from livestack_node.reservations import ReservationLedger

from test_hostbroker import FakePeer

GB = 1e9
CAP = 25.77 * GB
GPU0 = Device("gpu0", "h", {"vram_bytes": CAP}, reserved={"vram_bytes": 2 * GB})
GPU1 = Device("gpu1", "h", {"vram_bytes": CAP}, reserved={"vram_bytes": 2 * GB})


class Node(FakePeer):
    """A node that measures its cards and accepts any warm (split or not)."""

    def __init__(self, host, device, unit, resident=False, cards=(), free=None):
        super().__init__(host, device, unit, resident=resident)
        self.device_candidates = tuple(cards) or (device,)
        self.free = dict(free or {})          # card -> measured free VRAM bytes
        self.refreshes = 0

    def warm(self, kind, device=None, budget=None, **kw):
        self.calls.append(("warm", kind, kw.get("budgets") or budget))

    def refresh(self):
        self.refreshes += 1

    def device_memory(self):
        f = self.free.get(self.device_id)
        return {"vram_bytes": f} if f is not None else None

    def candidate_memory(self):
        return {d: {"free": {"vram_bytes": f}, "capacity": {"vram_bytes": CAP}}
                for d, f in self.free.items()}

    def report(self):
        return {}


# -- 08:01-08:15: a split grant reserves what it grants -------------------------

FLUX = Unit("flux", {"vram_bytes": 38 * GB}, priority=30, max_devices=2,
            per_device_min={"vram_bytes": 6 * GB}, reload_cost=120.0)
ASR = Unit("asr", {"vram_bytes": 8 * GB}, priority=10)
SMALL = Unit("small", {"vram_bytes": 1.2 * GB}, priority=30)


def test_an_arriving_split_load_holds_its_whole_grant_not_its_share():
    # The 08:01:47 split: a46c4c2e 23.77 GB (share 23.77), the other card 15.77 GB granted
    # for a 14.23 GB share. The worker sizes itself to the grant, so the 1.54 GB gap is
    # not free to anyone else while it loads.
    arriving = (
        Placement("flux", "gpu1", loaded_at=100.0, loading=True, served=False,
                  span=("gpu1", "gpu0"), share={"vram_bytes": 23.77 * GB},
                  reserved={"vram_bytes": 23.77 * GB}),
        Placement("flux", "gpu0", loaded_at=100.0, loading=True, served=False,
                  span=("gpu1", "gpu0"), share={"vram_bytes": 14.23 * GB},
                  reserved={"vram_bytes": 15.77 * GB}),
    )
    def ask(rows):
        return plan(WorldState(devices=(GPU0, GPU1), units={"flux": FLUX, "small": SMALL, "asr": ASR},
                               placements=rows + (Placement("asr", "gpu0", loaded_at=0.0),),
                               now=120.0, requests=(Request("r", "small", created_at=120.0),)))
    assert not ask(arriving).of(Grant), "1.2 GB does not fit in a gap the grant owns"
    share_only = tuple(Placement(p.kind, p.device_id, loaded_at=p.loaded_at, loading=True,
                                 served=False, span=p.span, share=p.share) for p in arriving)
    assert ask(share_only).of(Grant), "charged its share alone, the gap read as free"


def test_a_need_the_cards_cannot_hold_is_deferred_at_grant_time():
    # With FLUX's real need (36.4 GB weights + margins + a block per card, ~43 GB) and asr
    # on GPU0, the two cards hold 39.5 GB for it: the request waits for asr instead of being
    # granted a split that is refused ten minutes into the load.
    flux = Unit("flux", {"vram_bytes": 43.2 * GB}, priority=30, max_devices=2,
                per_device_min={"vram_bytes": 6 * GB})
    p = plan(WorldState(devices=(GPU0, GPU1), units={"flux": flux, "asr": ASR},
                        placements=(Placement("asr", "gpu0", loaded_at=0.0),), now=100.0,
                        requests=(Request("r", "flux", created_at=100.0, wait_budget_s=3600),)))
    assert not p.of(Load) and not p.of(Grant) and p.of(Defer)


def _split_broker(free):
    node = Node("h", "gpu1", FLUX, cards=("gpu1", "gpu0"), free=free)
    broker = HostBroker([GPU0, GPU1], [node], clock=lambda: 100.0)
    broker.commit_wait_s, broker.commit_poll_s = 0.05, 0.01
    return broker, node


def test_a_split_load_reserves_each_cards_grant_in_the_ledger():
    broker, node = _split_broker({"gpu0": 25.0 * GB, "gpu1": 25.0 * GB})
    p = broker.plan_and_apply([Request("r", "flux", created_at=100.0)])
    assert [g.request_id for g in p.of(Grant)] == ["r"]
    load = p.of(Load)[0]
    assert broker.reservations.reserved == {
        ("flux", d): {"vram_bytes": load.budgets[d]["vram_bytes"]} for d in load.devices}


def test_a_load_whose_cards_do_not_show_its_grant_is_not_started_and_the_grant_is_deferred():
    # A tenant Harmony did not place took 9 GB of gpu0 between the snapshot and the load.
    broker, node = _split_broker({"gpu0": 25.0 * GB, "gpu1": 25.0 * GB})
    real = broker.snapshot

    def then_filled(*a, **k):
        w = real(*a, **k)
        node.free["gpu0"] = 9.0 * GB
        return w
    broker.snapshot = then_filled
    p = broker.plan_and_apply([Request("r", "flux", created_at=100.0)])
    assert not [c for c in node.calls if c[0] == "warm"], "never started"
    assert not p.of(Grant) and [d.request_id for d in p.of(Defer)] == ["r"]
    assert "not committed" in p.of(Defer)[0].reason
    assert broker._in_flight == {} and broker.reservations.reserved == {}
    assert broker.reservations.events[-1]["type"] == "commit_refused"


# -- 07:00: a card filling between grant and load --------------------------------

TTS = Unit("tts", {"vram_bytes": 19 * GB}, priority=40, min_residency_s=0.0, serve_grace_s=0.0)
IMG = Unit("img", {"vram_bytes": 20 * GB}, priority=30)


def _evict_then_load(release_after):
    tts = Node("h", "gpu1", TTS, resident=True, free={"gpu1": 6.0 * GB})
    img = Node("h", "gpu1", IMG, free={"gpu1": 6.0 * GB})
    evicted = {}

    def evict(kind):                           # returns at once; memory comes back later
        tts.calls.append(("evict", kind)); tts._resident = False
        evicted["n"] = 0
    tts.evict = evict

    def refresh():                             # each read, one step closer to released
        if "n" in evicted:
            evicted["n"] += 1
            if evicted["n"] >= release_after:
                tts.free["gpu1"] = img.free["gpu1"] = 25.0 * GB
    img.refresh = refresh
    broker = HostBroker([GPU1], [tts, img], clock=lambda: 100.0)
    broker.commit_wait_s, broker.commit_poll_s = 0.3, 0.01
    return broker, tts, img


def test_a_load_waits_for_the_eviction_it_follows_to_release_the_memory():
    broker, tts, img = _evict_then_load(release_after=5)
    p = broker.plan_and_apply([Request("r", "img", created_at=100.0)])
    assert ("evict", "tts") in tts.calls
    assert [c[:2] for c in img.calls] == [("warm", "img")], "started once the card showed it"
    assert [g.request_id for g in p.of(Grant)] == ["r"]


def test_a_load_whose_card_never_frees_is_refused_and_the_eviction_stays_held():
    broker, tts, img = _evict_then_load(release_after=10 ** 9)
    p = broker.plan_and_apply([Request("r", "img", created_at=100.0)])
    assert not img.calls and [d.request_id for d in p.of(Defer)] == ["r"]
    # The next plan does not spend what the dying process still holds.
    w = broker.snapshot([Request("r2", "img", created_at=101.0)])
    assert w.held.get("gpu1", {}).get("vram_bytes") == 19 * GB
    assert not plan(w).of(Grant)


def test_an_eviction_is_released_when_the_memory_comes_back_or_reported_after_the_timeout():
    led = ReservationLedger(release_timeout_s=60, tolerance_bytes=0.5 * GB, log=lambda *_: None)
    led.release("tts", "gpu1", {"vram_bytes": 19 * GB}, now=0.0)
    led.reconcile("gpu1", {"vram_bytes": CAP}, {"vram_bytes": 6 * GB}, 0.0, set(), now=5.0)
    assert led.held("gpu1", measured=True) == {"vram_bytes": 19 * GB}     # still held
    led.reconcile("gpu1", {"vram_bytes": CAP}, {"vram_bytes": 25.5 * GB}, 0.0, set(), now=9.0)
    assert led.held("gpu1", measured=True) == {}                          # came back
    led.release("tts", "gpu1", {"vram_bytes": 19 * GB}, now=10.0)
    led.reconcile("gpu1", {"vram_bytes": CAP}, {"vram_bytes": 6 * GB}, 0.0, set(), now=75.0)
    assert led.held("gpu1", measured=True) == {}
    types = [e["type"] for e in led.events]
    assert "eviction_not_released" in types and types[-1] == "foreign_tenant"
    assert led.foreign["gpu1"] > 19 * GB                                  # never free


def test_a_foreign_tenant_is_kept_while_its_card_goes_unmeasured():
    led = ReservationLedger(tolerance_bytes=0.5 * GB, log=lambda *_: None)
    led.reconcile("gpu0", {"vram_bytes": CAP}, {"vram_bytes": 15 * GB}, 4 * GB, set(), now=1.0)
    assert round(led.foreign["gpu0"] / GB, 2) == 6.77
    assert led.events[-1]["type"] == "foreign_tenant"
    assert led.held("gpu0", measured=True) == {}                          # the reading covers it
    assert round(led.held("gpu0", measured=False)["vram_bytes"] / GB, 2) == 6.77


def test_the_broker_learns_how_long_a_load_takes():
    clock = {"t": 100.0}
    node = Node("h", "gpu1", IMG)
    broker = HostBroker([GPU1], [node], clock=lambda: clock["t"])
    broker.plan_and_apply([Request("r", "img", created_at=100.0)])
    clock["t"] = 157.0
    node._resident = True
    w = broker.snapshot([])
    assert w.load_s == {"img": 57.0}


# -- cost-aware eviction and batched swaps ---------------------------------------

FLASH = Unit("flash_next", {"vram_bytes": 22 * GB}, priority=110, min_residency_s=15.0,
             serve_grace_s=60.0)
DRAMA = Unit("drama3", {"vram_bytes": 19 * GB}, priority=25)
FLUXL = Unit("flux", {"vram_bytes": 20 * GB}, priority=30, serve_grace_s=60.0)
LLM = Unit("llm", {"vram_bytes": 22 * GB}, priority=10)
CARD = Device("gpu1", "h", {"vram_bytes": 24 * GB})


def over(placement, units, req_kind, now, budget, load_s=None, requests=()):
    return plan(WorldState(devices=(CARD,), units=units, placements=(placement,), now=now,
                           requests=(Request("r", req_kind, created_at=now, wait_budget_s=budget),)
                           + tuple(requests), load_s=load_s or {}),
                PlannerPolicy(unserved_protect_s=600.0))


def test_the_0811_case_flash_next_does_not_evict_a_flux_load_95_minutes_in():
    arriving = Placement("flux", "gpu1", loaded_at=1000.0, loading=True, served=False)
    assert not over(arriving, {"flux": FLUXL, "llm": LLM}, "llm", 1570.0, 59.66).of(Evict)


def test_a_unit_with_requests_queued_serves_them_before_the_card_switches():
    # 05:16: flash_next had critic calls queued; a TTS request with 30 s left took the
    # card two seconds after the load. Now one swap serves the whole batch.
    loaded = Placement("flash_next", "gpu1", loaded_at=1000.0, served=True,
                       last_busy_at=1100.0, queued=3)
    units = {"flash_next": FLASH, "drama3": DRAMA}
    assert not over(loaded, units, "drama3", 1200.0, 30.0).of(Evict)
    drained = Placement("flash_next", "gpu1", loaded_at=1000.0, served=True, last_busy_at=1100.0)
    assert over(drained, units, "drama3", 1200.0, 30.0).of(Evict)        # grace over, idle
    # The batch window bounds it: a queue that never drains does not keep the card forever.
    assert over(loaded, units, "drama3", 1301.0, 30.0).of(Evict)


def test_an_eviction_that_cannot_serve_the_request_in_time_is_not_made():
    # In its serve grace (to 1090); the request cannot wait 50 s. If its own load takes
    # longer than its budget, evicting throws the resident's reload away for nothing.
    graced = Placement("flash_next", "gpu1", loaded_at=1000.0, served=True, last_busy_at=1030.0)
    units = {"flash_next": FLASH, "drama3": DRAMA}
    assert not over(graced, units, "drama3", 1040.0, 30.0, load_s={"drama3": 45.0}).of(Evict)
    assert over(graced, units, "drama3", 1040.0, 30.0, load_s={"drama3": 12.0}).of(Evict)
    assert over(graced, units, "drama3", 1040.0, 30.0).of(Evict)          # unknown: as before


def test_an_idle_unit_in_demand_is_kept_as_long_as_its_reload_takes():
    # Between the Gettysburg review rounds FLUX sat idle for a minute or two; its serve
    # grace (60 s) ended and a critic call took the card, and the next round paid a
    # nine-minute reload. Measured load 550 s: kept 550 s after its last painting, and an
    # LLM request (200 s budget, 57 s load) does not throw that reload away.
    idle = Placement("flux", "gpu1", loaded_at=1000.0, served=True, last_busy_at=2000.0)
    units = {"flux": FLUXL, "llm": LLM}
    timing = {"flux": 550.0, "llm": 57.0}

    def ask(now, demand):
        return plan(WorldState(devices=(CARD,), units=units, placements=(idle,), now=now,
                               requests=(Request("r", "llm", created_at=now, wait_budget_s=200.0),),
                               load_s=timing, demand=demand))
    assert not ask(2120.0, {"flux": 2.0}).of(Evict)
    assert ask(2120.0, {}).of(Evict), "no demand for it: its reload is nobody's cost"
    assert ask(2551.0, {"flux": 2.0}).of(Evict), "past its reload time it may go"


def test_a_unit_served_every_20_s_yields_one_batch_window_after_a_request_began_waiting():
    # 10:32: flash_next answered a critic call every 20 s, so its serve grace never
    # ended, and a FLUX painting (budget 1800 s) waited behind it indefinitely.
    busy_often = Placement("flash_next", "gpu1", loaded_at=1000.0, served=True,
                           last_busy_at=1995.0)
    units = {"flash_next": FLASH, "flux": FLUXL}

    def ask(waiting_since):
        return plan(WorldState(devices=(CARD,), units=units, placements=(busy_often,), now=2000.0,
                               requests=(Request("r", "flux", created_at=waiting_since,
                                                 wait_budget_s=1800.0),)),
                    PlannerPolicy(batch_window_s=300.0))
    grace = max(FLASH.serve_grace_s, 0.0) or 300.0
    assert not ask(2000.0 - min(grace, 300.0) + 5).of(Evict), "inside its grace: the stream keeps it"
    assert [e.kind for e in ask(1699.0).of(Evict)] == ["flash_next"], "then the card switches"


def test_a_waiter_gets_the_card_once_it_has_waited_the_units_reload():
    """xc-tower 2026-12-04: drama3 behind a flash_next stream that never paused. flash_next
    reloads in 50 s; a request that has waited longer than that gets the card, well inside
    the 300 s batch window."""
    busy_often = Placement("flash_next", "gpu1", loaded_at=1000.0, served=True, last_busy_at=1999.0)
    units = {"flash_next": FLASH, "flux": FLUXL}

    def ask(waiting_since):
        return plan(WorldState(devices=(CARD,), units=units, placements=(busy_often,), now=2000.0,
                               requests=(Request("r", "flux", created_at=waiting_since,
                                                 wait_budget_s=600.0),),
                               load_s={"flash_next": 50.0}),
                    PlannerPolicy(batch_window_s=300.0))
    patience = max(50.0, FLASH.serve_grace_s)
    assert not ask(2000.0 - patience + 5).of(Evict)
    assert [e.kind for e in ask(2000.0 - patience - 5).of(Evict)] == ["flash_next"]


def test_a_split_after_an_exclusive_victim_is_not_given_more_than_the_card_less_its_reserve():
    excl = Unit("excl", {"vram_bytes": 22 * GB}, priority=110, exclusive_device=True)
    flux = Unit("flux", {"vram_bytes": 38 * GB}, priority=30, max_devices=2,
                per_device_min={"vram_bytes": 6 * GB})
    p = plan(WorldState(devices=(GPU0, GPU1), units={"excl": excl, "flux": flux},
                        placements=(Placement("excl", "gpu1", loaded_at=0.0),), now=100.0,
                        requests=(Request("r", "flux", created_at=100.0),)))
    load = p.of(Load)[0]
    assert all(load.shares[d]["vram_bytes"] <= CAP - 2 * GB for d in load.devices), load.shares
    assert all(load.budgets[d]["vram_bytes"] <= CAP - 2 * GB for d in load.devices), load.budgets


def test_a_load_still_being_committed_is_not_dropped_as_ended():
    # 10:31:14: the FLUX load waited in its commit step while its node (not yet asked)
    # reported it neither resident nor loading; after 15 s the broker dropped the
    # in-flight record and gave the card back to flash_next.
    clock = {"t": 100.0}
    img = Node("h", "gpu1", IMG, free={"gpu1": 25.0 * GB})
    img.settled_absent = lambda: frozenset({"img"})
    seen = []
    committing = {"on": False}

    def refresh():
        if not committing["on"]:
            return
        clock["t"] += 20.0
        committing["on"] = False                  # this snapshot reads the real card
        img.free["gpu1"] = 25.0 * GB
        seen.append([p for p in broker.snapshot([]).placements if p.kind == "img"])
        committing["on"] = len(seen) < 3
        img.free["gpu1"] = 6.0 * GB if committing["on"] else 25.0 * GB
    img.refresh = refresh
    broker = HostBroker([GPU1], [img], clock=lambda: clock["t"])
    real = broker.snapshot

    def then_slow(*a, **k):
        w = real(*a, **k)
        if not seen:
            committing["on"] = True                # the card is still releasing
            img.free["gpu1"] = 6.0 * GB
        return w
    broker.snapshot = then_slow
    broker.commit_wait_s, broker.commit_poll_s = 5.0, 0.0
    broker.plan_and_apply([Request("r", "img", created_at=100.0)])
    assert all(rows and rows[0].loading for rows in seen), "held while it commits"
    assert [c[:2] for c in img.calls] == [("warm", "img")]
