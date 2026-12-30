"""A small program takes part of a card beside a resident model; nothing is evicted or drained.

2026-12-29: six 3 GiB browser checks each took an exclusive lease. Behind a busy model a lease
stayed `draining` for 120 s and ended in a timeout, and meanwhile fenced the card for everyone.
"""
import json
import sys

import pytest

from livestack_node import exclusive_run, fenced_exclusive_run, gpu_run
from livestack_node.client import LeaseLost
from livestack_node.gpu_need import rank, validate
from livestack_node.hostbroker import HostBroker
from livestack_node.planner import (Defer, Device, Grant, Load, Placement, Request, Residency, Unit,
                                    WorldState, plan)

from test_gpu_need import advert, card, facts

GB = 1_000_000_000


class Peer:
    host_id, device_id, base = "h", "h/0", "peer"

    def __init__(self, *, holds=8 * GB, busy=True):
        self.busy, self.free, self.calls = busy, 24 * GB - holds, []
        self.unit = Unit("llm", {"vram_bytes": holds}, priority=20, residency=Residency.UNPINNED, min_residency_s=0)
        self.big = Unit("big", {"vram_bytes": 15 * GB}, priority=30, residency=Residency.UNPINNED, min_residency_s=0)

    def units(self):
        return {"llm": self.unit, "big": self.big}

    def placements(self):
        return [Placement("llm", "h/0", loaded_at=0.0, busy=self.busy)]

    def device_memory(self):
        return {"vram_bytes": self.free}

    def device_capacity(self):
        return {"vram_bytes": 24 * GB}

    def warm(self, kind, device=None, budget=None):
        self.calls.append(("warm", kind))

    def evict(self, kind):
        self.calls.append(("evict", kind))

    def reclaim(self):
        return {}


@pytest.fixture
def broker():
    clock = [1000.0]
    peer = Peer()
    b = HostBroker([Device("h/0", "h", capacity={"vram_bytes": 24 * GB}, reserved={"vram_bytes": 0})],
                   [peer], clock=lambda: clock[0])
    b.commit_wait_s = 0
    b.clock_cell, b.peer = clock, peer
    return b


def test_it_sits_beside_a_busy_model_without_a_drain_or_an_eviction(broker):
    out = broker.share_card("h/0", "qa", 3 * GB)
    assert out["granted"] and out["busy"] == ["llm"]
    assert broker.exclusive_store.active() == [] and broker.peer.calls == []


def test_the_claim_is_not_free_to_a_model_load_until_it_is_released(broker):
    ask = lambda i: broker.plan_and_apply([Request(i, "big", created_at=1000.0)])
    lease = broker.share_card("h/0", "qa", 3 * GB)["lease_id"]
    p = ask("a")                                   # 24 - 8 - 3 = 13 of 15 GB
    assert not p.of(Grant) and not p.of(Load) and "held by small jobs" in p.of(Defer)[0].reason
    assert broker.share_release(lease)
    assert ask("b").of(Grant)


def test_the_programs_own_memory_is_not_counted_twice(broker):
    broker.share_card("h/0", "qa", 3 * GB)
    broker.peer.free -= 3 * GB                     # the browser now shows in the reading
    broker.plan_and_apply([])
    card = broker.capacity_advert()["cards"][0]
    assert card["free"]["vram_bytes"] == 13 * GB and card["foreign"]["vram_bytes"] == 0
    assert card["busy"] == ["llm"] and card["shared"] == [{"owner": "qa", "vram_bytes": 3.0 * GB}]


def test_no_room_is_refused_with_the_figures_and_claims_not_yet_visible_count(broker):
    assert broker.share_card("h/0", "qa", 10 * GB)["granted"]
    out = broker.share_card("h/0", "qa", 10 * GB)
    assert not out["granted"] and "5.6 GiB free" in out["reason"] and len(broker.reservations.shared) == 1


def test_a_claim_that_stops_renewing_gives_its_room_back(broker):
    lease = broker.share_card("h/0", "qa", 15 * GB, ttl_s=60)["lease_id"]
    broker.clock_cell[0] += 50
    assert broker.share_heartbeat(lease, 60)["ok"]
    broker.clock_cell[0] += 61
    assert not broker.share_heartbeat(lease, 60)["ok"]
    assert broker.share_card("h/0", "qa", 15 * GB)["granted"]


def test_a_leased_card_is_not_shared_and_a_shared_card_is_not_leased(broker):
    broker.peer.busy = False
    lease = broker.share_card("h/0", "qa", 3 * GB)["lease_id"]
    record = broker.exclusive_store.begin("train", "h/0", "train", GB, 60.0, 60.0, broker._now())
    record = broker._drive_exclusive(record)
    assert record["state"] == "draining" and record["blockers"] == [{"type": "shared_job", "owner": "qa"}]
    assert "leased by train" in broker.share_card("h/0", "qa", 3 * GB)["reason"]
    broker.share_release(lease)
    assert broker._drive_exclusive(record)["state"] == "exclusive"


def test_a_restarted_broker_takes_a_claim_up_again_but_not_under_a_lease(broker):
    claim = {"device_id": "h/0", "owner": "qa", "vram_bytes": 3 * GB}
    assert broker.share_heartbeat("shared-lease-old", claim=claim)["ok"]
    assert broker.reservations.held("h/0", True) == {"vram_bytes": 3.0 * GB}
    broker.share_release("shared-lease-old")
    broker.exclusive_store.begin("train", "h/0", "train", GB, 60.0, 60.0, broker._now())
    assert not broker.share_heartbeat("shared-lease-old", claim=claim)["ok"]


def test_the_http_route_grants_renews_releases_and_checks_its_input(broker):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from livestack_node.hostd import build_app
    client = TestClient(build_app(broker))
    body = {"device_id": "h/0", "owner": "qa", "vram_bytes": 3 * GB}
    lease = client.post("/harmony/gpu/share", json=body).json()["lease_id"]
    assert client.post(f"/lease/{lease}/heartbeat", json={"ttl_seconds": 120, "shared": body}).json()["ok"] is True
    assert client.post(f"/lease/{lease}/release", json={}).json() == {"ok": True}
    for bad in ({**body, "vram_bytes": True}, {**body, "owner": ""}, {**body, "device_id": "h/9"}, {**body, "ttl_seconds": 0}):
        assert client.post("/harmony/gpu/share", json=bad).status_code == 400


def shared_order(*cards, **need):
    ads = [advert(c["host"], c) for c in cards]
    return rank(validate({"vram_gib": 3, **need}), ads, {a["host"]: facts(shares_cards=True) for a in ads}, "qa", share=True)


def test_an_idle_card_comes_before_an_idle_model_before_a_busy_one():
    rows = shared_order({**card("busy/0", free=8, residents=["m"], placed=16), "busy": ["m"]},
                        card("resident/0", free=8, residents=["m"], placed=16), card("idle/0", cap=32, free=32),
                        {**card("shared/0", cap=8, free=8), "shared": [{"owner": "qa"}]},
                        card("leased/0", leased="draining", by="x"), card("full/0", free=2, residents=["m"], placed=22))
    assert [r["device"] for r in rows if r["fits"]] == ["idle/0", "resident/0", "shared/0", "busy/0"]
    assert all(r["share"] and r["evicts"] == [] for r in rows if r["fits"])
    assert {r["device"]: r["why_not"] for r in rows if not r["fits"]} == {
        "leased/0": "leased by x", "full/0": "2.0 GiB free beside m, the job needs 3"}


def test_a_host_on_an_older_release_still_gives_a_whole_card_and_an_occupied_one_last():
    ads = [advert("old", card("old/0", free=8, residents=["m"], placed=16)), advert("bare", card("bare/0", free=24)),
           advert("new", {**card("new/0", free=8, residents=["m"], placed=16), "busy": ["m"]})]
    known = {"old": facts(), "bare": facts(), "new": facts(shares_cards=True)}
    rows = rank(validate({"vram_gib": 3}), ads, known, "qa", share=True)
    assert [(r["device"], r.get("share", False)) for r in rows] == [("bare/0", False), ("new/0", True), ("old/0", False)]


def test_the_started_command_shares_only_where_the_plan_said_so():
    def script(**choice):
        return gpu_run.remote_script({"device": "a/0", "cuda_visible": "GPU-zero", "runner": facts()["runner"], **choice}, "u",
                                     owner="qa", vram_gib=3, workdir="~/", max_seconds=60, marker="m", command=["true"])
    assert "--shared" in script(share=True) and "--shared" not in script()


@pytest.fixture
def runner(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setenv("HARMONY_WARM_FENCE_DIR", str(tmp_path / "fence"))
    monkeypatch.setattr(exclusive_run, "share", lambda b, d, o, n: (
        {"granted": True, "device_id": d, "lease_id": "shared-lease-1", "busy": []}, b))
    monkeypatch.setattr(exclusive_run, "_post", lambda url, body: calls.append((url, body)) or {"ok": True, "busy": ["llm"]})

    def go(code):
        return calls, fenced_exclusive_run.run([sys.executable, "-c", code], device_id="h/0", owner="qa", broker="http://b",
                                               min_free_bytes=3 * GB, heartbeat_seconds=.05, shared=True)
    return go


def test_the_runner_carries_its_claim_reports_its_company_and_releases(runner, capfd):
    calls, status = runner("import time;time.sleep(.4)")
    assert status == 0 and calls[0][1]["shared"] == {"device_id": "h/0", "owner": "qa", "vram_bytes": 3 * GB}
    assert calls[-1][0].endswith("/shared-lease-1/release")
    last = json.loads(capfd.readouterr().err.strip().splitlines()[-1])
    assert last == {"state": "shared-ended", "device_id": "h/0", "beside_busy": ["llm"]}


def test_shared_jobs_run_together_and_never_beside_an_exclusive_one(runner, monkeypatch, tmp_path):
    from livestack_node.warm_gate import gate
    with gate("h/0"):
        assert runner("pass")[1] == 0
    with gate("h/0", exclusive=True), pytest.raises(LeaseLost):
        runner("pass")


H3 = Unit("h3", {"vram_bytes": 21 * GB, "ram_bytes": 34 * GB}, priority=115)
LLM = Unit("llm", {"vram_bytes": 20 * GB}, priority=110, min_residency_s=0)


@pytest.mark.parametrize("lease,waited,busy,says", [
    ({"state": "draining", "owner": "qa"}, 0, True, "leased by qa (draining), and llm more important"),
    (None, 0, False, "llm more important (110 against 115)"),
    (None, 300, True, "llm busy"),
])
def test_a_unit_that_needs_host_ram_is_refused_with_each_cards_reason(lease, waited, busy, says):
    world = WorldState(devices=(Device("h/0", "h", {"vram_bytes": 24 * GB}),), units={"h3": H3, "llm": LLM},
                       placements=(Placement("llm", "h/0", loaded_at=0.0, busy=busy),), now=1000.0,
                       hosts={"h": {"ram_bytes": 60 * GB}}, device_leases={"h/0": lease} if lease else {},
                       requests=(Request("r", "h3", created_at=1000.0 - waited, selector={"device_id": "h/0"}),))
    reason = plan(world).of(Defer)[0].reason
    assert reason.startswith("no device can fit even with preemption: h/0: ") and says in reason[:240]
