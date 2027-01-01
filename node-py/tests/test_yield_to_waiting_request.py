"""A waiting request gets the room of a unit that is never idle.

xc-tower-ubuntu 2026-12-24 19:20-19:45 EST: a two-card FLUX request waited while qwen4_35b
answered a steady stream on one of the cards. The planner takes only idle units, so it
tried when it happened to see one, and twice a new call got there first (409)."""
import json
import threading
import time

import pytest

from livestack_node import drains, transport
from livestack_node.planner import (
    Defer, Device, Evict, Grant, Load, Placement, Request, Residency, Unit, WorldState, Yield, plan,
)

CARDS = (Device("gpu0", "h", {"vram_bytes": 24.0}), Device("gpu1", "h", {"vram_bytes": 24.0}))
LLM = Unit("llm", {"vram_bytes": 21.0}, priority=110, min_residency_s=60.0, serve_grace_s=30.0)
BIG = Unit("big", {"vram_bytes": 41.0}, priority=30, max_devices=2)
TTS = Unit("tts", {"vram_bytes": 19.0}, priority=30)
UNITS = {"llm": LLM, "big": BIG, "tts": TTS}
NOW = 10_000.0


def world(kind="big", waited=120.0, budget=1800.0, units=UNITS, cards=CARDS, load_s=None, **llm):
    at = {"loaded_at": 1000.0, "busy": True, "last_busy_at": NOW, "can_yield": True, **llm}
    return WorldState(devices=cards, units=units, placements=(Placement("llm", "gpu0", **at),),
                      now=NOW, load_s=load_s or {},
                      requests=(Request("r1", kind, created_at=NOW - waited, wait_budget_s=budget),))


def asked(p):
    assert not p.of(Evict) and not p.of(Load) and not p.of(Grant)
    assert [d.request_id for d in p.of(Defer)] == ["r1"]
    return [y.kind for y in p.of(Yield)]


@pytest.mark.parametrize("kind,cards", [("big", CARDS), ("tts", CARDS[:1])])
def test_a_busy_unit_in_the_way_is_asked_to_yield_then_evicted_once_idle(kind, cards):
    p = plan(world(kind, cards=cards))
    assert asked(p) == ["llm"]
    assert "llm asked to finish" in p.of(Defer)[0].reason
    done = plan(world(kind, cards=cards, busy=False))
    assert [e.kind for e in done.of(Evict)] == ["llm"] and not done.of(Yield)
    assert [g.kind for g in done.of(Grant)] == [kind]


def test_a_unit_with_no_warm_copy_elsewhere_is_asked_after_a_minute():
    assert asked(plan(world(can_yield=False, waited=50.0))) == []
    assert asked(plan(world(can_yield=False, waited=61.0))) == ["llm"]


@pytest.mark.parametrize("priority,stands_aside", [(105, ["llm"]), (115, [])])
def test_with_one_copy_the_declared_rank_decides(priority, stands_aside):
    # zz-dragon 2027-01-01: video at 115 waited 360 s behind the LLM at 110 and was refused.
    units = {**UNITS, "video": Unit("video", {"vram_bytes": 21.0}, priority=priority)}
    w = world("video", waited=300.0, budget=60.0, units=units, cards=CARDS[:1], can_yield=False)
    assert asked(plan(w)) == stands_aside


def test_protection_holds_against_yielding_as_it_does_against_eviction():
    assert asked(plan(world(waited=5.0))) == []                       # within its serve grace
    assert asked(plan(world(loaded_at=NOW - 20.0))) == []             # within its floor
    assert asked(plan(world(load_s={"llm": 200.0}))) == []            # 120 s waited < its reload


def test_waiting_never_entitles_a_request_to_stop_more_important_work():
    # After an hour the request has aged to -50, past the unit's 25: idle, the unit would
    # be evicted for it. Busy (someone dictating), it is left alone.
    speech = {**UNITS, "llm": Unit("llm", {"vram_bytes": 21.0}, priority=25)}
    assert asked(plan(world(waited=3600.0, units=speech))) == []
    pinned = {**UNITS, "llm": Unit("llm", {"vram_bytes": 21.0}, priority=110,
                                   residency=Residency.HARD_PIN)}
    assert asked(plan(world(units=pinned))) == []


def test_a_request_that_could_not_use_the_room_stops_nobody():
    assert asked(plan(world(budget=None))) == []                      # it does not wait
    assert asked(plan(world(budget=60.0, load_s={"big": 90.0}))) == []


def test_every_victim_is_held_until_the_last_one_is_idle():
    from dataclasses import replace
    w = world(busy=False)
    units = {**UNITS, "llm2": Unit("llm2", {"vram_bytes": 21.0}, priority=110)}
    other = Placement("llm2", "gpu1", loaded_at=1000.0, busy=True, last_busy_at=NOW, can_yield=True)
    assert sorted(asked(plan(replace(w, units=units, placements=w.placements + (other,))))) == ["llm", "llm2"]


def test_room_elsewhere_asks_nobody():
    p = plan(world("tts"))                                            # gpu1 is free
    assert not p.of(Yield) and [g.device_id for g in p.of(Grant)] == ["gpu1"]


# -- the drain the waiting request holds ------------------------------------------

@pytest.fixture
def clock(tmp_path, monkeypatch):
    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    now = [time.time()]
    monkeypatch.setattr(drains.time, "time", lambda: now[0])
    return now


def fence(kind="llm"):
    return drains.serving_fence("http://node/livestack", kind)


def test_the_fence_is_renewed_while_the_planner_asks_and_bounded(clock):
    store = drains.DrainStore(clock=lambda: clock[0])
    held = drains.Yields(store, "r1", "histo")
    held.sync({"llm": "big"})
    drain_id = fence()["drain_id"]
    for _ in range(14):
        clock[0] += 20
        held.sync({"llm": "big"})
        assert fence()["drain_id"] == drain_id
    clock[0] += 20
    held.sync({"llm": "big"})                       # YIELD_MAX_S: a call that will not end
    assert fence() is None and store.records[drain_id]["state"] == "timeout"
    held.sync({"llm": "big"})
    assert fence() is None and len(store.records) == 1


def test_a_fence_the_planner_stops_asking_for_lapses_and_may_be_asked_again(clock):
    store = drains.DrainStore(clock=lambda: clock[0])
    held = drains.Yields(store, "r1", None)
    held.sync({"llm": "big"})
    clock[0] += 10
    held.sync({})                                   # one pass that says nothing
    assert fence() is not None
    clock[0] += 21
    held.sync({})
    assert fence() is None and store.fence_for("llm") is None
    held.sync({"llm": "big"})
    assert fence() is not None
    store.update(held.held["llm"], state="cancelled")            # an operator says no
    held.sync({"llm": "big"})
    assert fence() is None


def test_the_fence_lapses_without_its_broker_and_a_restart_closes_it(clock):
    store = drains.DrainStore(clock=lambda: clock[0])
    drains.Yields(store, "r1", None).sync({"llm": "big"})
    node = store.start("node", "http://other/livestack", ["x"], "restart", 600, None)
    clock[0] += drains.YIELD_LEASE_S + 1
    assert fence() is None
    again = drains.DrainStore(clock=lambda: clock[0])
    assert [r["state"] for r in again.recover()] == ["interrupted"]
    assert again.fence_for("llm") is None
    assert again.records[node["drain_id"]]["state"] == "fencing"


def test_someone_elses_drain_is_neither_doubled_nor_closed(clock):
    store = drains.DrainStore(clock=lambda: clock[0])
    theirs = store.start("unit", "llm", ["llm"], "maintenance", 600, "ops")
    held = drains.Yields(store, "r1", None)
    held.sync({"llm": "big"})
    held.close("done")
    assert len(store.records) == 1 and fence()["drain_id"] == theirs["drain_id"]


# -- through POST /admit ----------------------------------------------------------

class _Plan:
    def __init__(self, *actions):
        self.actions = actions

    def of(self, cls):
        return [a for a in self.actions if isinstance(a, cls)]

    def summary(self):
        return ""


class _Broker:
    peers, device_config, fleet_principals = [], {}, None

    def __init__(self, idle_after=10**9, dispatch=True):
        self.idle_after, self.dispatch, self.passes, self.fenced = idle_after, dispatch, 0, []

    def plan_and_apply(self, requests, _last):
        self.passes += 1
        self.fenced.append(fence() is not None)
        rid = requests[0].id
        if self.passes > self.idle_after:
            return _Plan(Grant(request_id=rid, kind="big", device_id="gpu0"))
        return _Plan(Yield(rid, "llm", "gpu0", "big"), Defer(rid, "llm asked to finish"))

    def emit_admit(self, *a, **k):
        pass


@pytest.fixture
def admit(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from livestack_node import hostd
    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    monkeypatch.setenv("LIVESTACK_REPLAN_INTERVAL", "0")
    monkeypatch.setattr(hostd, "ADMIT_WAIT_POLL_S", 0.01)

    def ask(broker, **body):
        client = TestClient(hostd.build_app(broker), raise_server_exceptions=False)
        return client.post("/admit", json={"kind": "big", **body}).json()
    ask.records = lambda: json.loads((tmp_path / "drains.json").read_text())
    return ask


def test_the_unit_is_fenced_until_the_request_is_placed(admit):
    broker = _Broker(idle_after=3)
    assert admit(broker, id="r1", wait_s=5)["granted"] is True
    assert broker.fenced == [False, True, True, True]
    row, = admit.records()
    assert (row["scope"], row["target"], row["waiter"], row["state"]) == ("unit", "llm", "r1", "done")
    assert fence() is None


def test_the_fence_ends_with_a_request_that_gives_up(admit):
    assert admit(_Broker(), wait_s=0.1)["granted"] is False
    assert [r["state"] for r in admit.records()] == ["cancelled"] and fence() is None


def test_an_observing_broker_fences_nothing(admit):
    broker = _Broker(dispatch=False)
    admit(broker, wait_s=0.1)
    assert not any(broker.fenced)


# -- an eviction the node refuses -------------------------------------------------

def test_a_refused_eviction_is_a_wait_not_a_fault():
    from livestack_node.hostbroker import HostBroker, Peer

    class _Node(Peer):
        host_id, device_id = "h", "gpu0"

        def __init__(self):
            self.warmed = []

        def units(self):
            return {"llm": LLM, "tts": TTS}

        def placements(self):
            return [Placement("llm", "gpu0", loaded_at=1.0)]

        def evict(self, kind):
            raise transport.HTTPError("http://node", 409, "Conflict", {}, None)

        def device_memory(self):
            return None

        def device_capacity(self):
            return None

        def warm(self, kind, **_k):
            self.warmed.append(kind)

    node = _Node()
    broker = HostBroker(devices=[CARDS[0]], peers=[node], clock=lambda: NOW)
    req = Request("r1", "tts", created_at=NOW, wait_budget_s=600.0)
    p = broker.plan_and_apply([req], {})
    assert not p.of(Evict) and not p.of(Load) and not p.of(Grant)
    assert "took new work" in p.of(Defer)[0].reason
    assert broker.reservations.releasing == {} and not broker._in_flight and not node.warmed


def test_what_a_node_says_about_yielding_reaches_the_planner_and_the_fleet_view():
    from livestack_node.hostbroker import HostBroker, RestPeer
    peer = RestPeer("http://node:8188/livestack")
    snap = {"device_id": "gpu0", "host_id": "h", "units": [
        {"kind": "llm", "priority": 110, "residency": 2, "resident": True, "busy": True,
         "footprint": {"vram_bytes": 21.0}, "can_yield": True, "fenced": True},
        {"kind": "tts", "priority": 30, "residency": 2, "resident": True, "busy": False,
         "footprint": {"vram_bytes": 1.0}}]}
    peer._s = lambda: snap
    assert {p.kind: p.can_yield for p in peer.placements()} == {"llm": True, "tts": False}
    assert peer.report()["fenced"] == ["llm"]
    broker = HostBroker(devices=list(CARDS), peers=[peer], clock=lambda: NOW)
    broker.peer_units = {(k, peer.base): UNITS[k] for k in ("llm", "tts")}
    broker.peer_report = {peer.base: {"at": time.time(), "resident": {"llm": True, "tts": False},
                                      **peer.report()}}
    broker.roster.seed(peer.base)
    rows = [u for h in broker.fleet_view()["hosts"].values() for n in h["nodes"] for u in n.get("units", [])]
    assert {u["kind"]: u.get("fenced") for u in rows} == {"llm": True, "tts": None}
