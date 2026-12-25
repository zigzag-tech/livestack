"""HostBroker: cross-process preemption on one shared GPU (the real single-host
case — polyasr/polytts/chipgen are separate processes). Fake peers stand in for the
three servers; we assert the broker dispatches the right warm/evict calls."""
import time
from dataclasses import replace

import pytest

from livestack_node.measure import measure_footprint
from livestack_node.hostbroker import HostBroker, _UnitTelemetry
from livestack_node.planner import Device, Defer, Grant, Load, Unit, Placement, Request, Residency
from livestack_node.ledger import JsonlLedger, validate


class FakePeer:
    def __init__(self, host, device, unit, resident=False, busy=False):
        self.host_id = host
        self.device_id = device
        self._unit = unit
        self._resident = resident
        self._busy = busy
        self.calls = []

    def units(self):
        return {self._unit.kind: self._unit}

    def placements(self):
        if not self._resident:
            return []
        return [Placement(self._unit.kind, self.device_id, loaded_at=0, busy=self._busy)]

    def warm(self, kind, device=None, budget=None):
        self.calls.append(("warm", kind)); self._resident = True

    def evict(self, kind):
        self.calls.append(("evict", kind)); self._resident = False


def make_host(tts_busy=False, chip_busy=False):
    dev = Device("gpu0", "node_d", capacity={"vram": 24}, reserved={"vram": 1})
    asr = FakePeer("node_d", "gpu0",
                   Unit("align", {"vram": 10}, priority=10, residency=Residency.HARD_PIN,
                        min_resident=1, reload_cost=8))
    tts = FakePeer("node_d", "gpu0",
                   Unit("tts", {"vram": 9}, priority=20, residency=Residency.SOFT_PIN,
                        reload_cost=6),
                   resident=True, busy=tts_busy)
    chip = FakePeer("node_d", "gpu0",
                    Unit("chipgen", {"vram": 5}, priority=30, residency=Residency.UNPINNED,
                         reload_cost=4),
                    resident=True, busy=chip_busy)
    return HostBroker([dev], [asr, tts, chip], clock=lambda: 1000.0), asr, tts, chip


def test_align_request_preempts_idle_chipgen_in_other_process():
    broker, asr, tts, chip = make_host()
    dev = broker.admit(Request("r1", "align", created_at=1000))
    assert dev == "gpu0"
    assert ("evict", "chipgen") in chip.calls    # broker told the chipgen PROCESS to evict
    assert ("warm", "align") in asr.calls        # and the asr process to warm
    assert ("evict", "tts") not in tts.calls     # more-important TTS left alone


def test_status_telemetry_counts_grants_and_only_successful_evictions(tmp_path):
    broker, _, _, _ = make_host()
    broker.ledger = JsonlLedger(str(tmp_path / "telemetry.jsonl"))
    assert broker.admit(Request("r1", "align", created_at=1000)) == "gpu0"

    ledger_rows = broker.ledger.read()
    assert ledger_rows
    by_kind = broker.status_counters(now=time.time())["by_kind"]
    assert broker.ledger.read() == ledger_rows
    def counts(kind, name):
        return sum(row["count"] for row in by_kind[kind][name])

    assert counts("align", "admitted") == 1
    assert counts("chipgen", "evicted") == 1
    assert counts("align", "evicted") == 0


def test_failed_eviction_dispatch_does_not_increment_telemetry():
    broker, _, _, chip = make_host()

    def fail_eviction(kind):
        raise ConnectionError(f"cannot evict {kind}")

    chip.evict = fail_eviction
    try:
        broker.plan_and_apply([Request("r1", "align", created_at=1000)])
    except ConnectionError:
        pass
    else:
        raise AssertionError("failed eviction dispatch unexpectedly succeeded")

    counters = broker.status_counters(now=time.time())["by_kind"]
    assert counters == {}


def test_lease_telemetry_keeps_unknown_outcomes_unknown():
    broker = HostBroker([], [], clock=lambda: 0.0)
    completed = broker.hosted_checkout("build-host", "build", "owner", now=0.0)
    assert broker.hosted_release(completed, caller_ok=True, job_wall_s=2.0, now=1.0)
    failed = broker.hosted_checkout("build-host", "build", "owner", now=2.0)
    assert broker.hosted_release(failed, caller_ok=False, job_wall_s=1.0, now=3.0)
    unreported = broker.hosted_checkout("build-host", "build", "owner", now=4.0)
    assert broker.hosted_release(unreported, now=5.0)
    expired = broker.hosted_checkout("build-host", "build", "owner", now=6.0)
    assert not broker.hosted_heartbeat(expired, now=127.0)

    row = broker.status_counters(now=time.time())["by_kind"]["build"]
    assert sum(bucket["count"] for bucket in row["completed"]) == 1
    assert sum(bucket["count"] for bucket in row["failed"]) == 1
    assert row["latency_sample_count"] == 2
    assert row["p50_ms"] == 1000.0
    assert row["p95_ms"] == 2000.0


def test_telemetry_bounds_buckets_latency_samples_kinds_and_counts():
    telemetry = _UnitTelemetry(lambda: 0.0)
    for minute in range(61):
        telemetry.increment("align", "admitted", now=minute * 60)
    for value in range(257):
        telemetry.record_latency("align", value, now=3600)

    state = telemetry._by_kind["align"]
    current = int(telemetry.MAX_COUNT)
    state["buckets"]["failed"][3600] = current - 1
    telemetry.increment("align", "failed", now=3600)
    telemetry.increment("align", "failed", now=3600)

    for index in range(telemetry.MAX_KINDS):
        telemetry.ensure(f"kind-{index}", now=3600)
    telemetry.ensure("omitted-kind", now=3600)
    result = telemetry.snapshot(now=3600)

    row = result["by_kind"]["align"]
    assert len(row["admitted"]) == 60
    assert row["admitted"][0]["start_s"] == 60
    assert row["latency_sample_count"] == 256
    assert row["p50_ms"] == 128000.0
    assert row["p95_ms"] == 244000.0
    failed = next(bucket for bucket in row["failed"] if bucket["start_s"] == 3600)
    assert failed == {"start_s": 3600, "count": telemetry.MAX_COUNT,
                      "saturated": True}
    assert len(result["by_kind"]) == telemetry.MAX_KINDS
    assert result["truncated_unit_kinds"] is True
    assert telemetry.MAX_COUNT == (1 << 53) - 1


class DownPeer:
    """A model server that is unreachable this cycle: every accessor raises."""
    host_id = "node_d"
    device_id = "gpu0"

    def units(self):
        raise ConnectionError("peer down")

    def placements(self):
        raise ConnectionError("peer down")

    def device_memory(self):
        raise ConnectionError("peer down")

    def device_capacity(self):
        raise ConnectionError("peer down")

    def warm(self, kind, device=None, budget=None):
        raise ConnectionError("peer down")

    def evict(self, kind):
        raise ConnectionError("peer down")


def test_broker_tolerates_down_peer_and_still_evicts():
    # One of the three model servers is unreachable this cycle. It must NOT blind the
    # whole arbiter (which would make the caller fail-open and OOM): the broker skips
    # the down peer and still plans over the survivors — evicting the idle UNPINNED
    # chipgen (in its own process) to admit the HARD_PIN align (in another).
    dev = Device("gpu0", "node_d", capacity={"vram": 16}, reserved={"vram": 1})
    asr = FakePeer("node_d", "gpu0",
                   Unit("align", {"vram": 12}, priority=10, residency=Residency.HARD_PIN,
                        min_resident=1, reload_cost=8))
    chip = FakePeer("node_d", "gpu0",
                    Unit("chipgen", {"vram": 5}, priority=30, residency=Residency.UNPINNED,
                         reload_cost=4),
                    resident=True)
    broker = HostBroker([dev], [asr, DownPeer(), chip], clock=lambda: 1000.0)
    granted = broker.admit(Request("r1", "align", created_at=1000))
    assert granted == "gpu0"                      # planned + granted despite the down peer
    assert ("evict", "chipgen") in chip.calls     # idle UNPINNED still evicted over the survivor
    assert ("warm", "align") in asr.calls


def test_align_defers_when_lower_priority_all_busy():
    broker, asr, tts, chip = make_host(tts_busy=True, chip_busy=True)
    dev = broker.admit(Request("r1", "align", created_at=1000))
    assert dev is None                            # 时间换空间: wait, don't interrupt busy work
    assert ("evict", "chipgen") not in chip.calls
    assert ("evict", "tts") not in tts.calls


def test_measure_footprint_captures_peak_activation():
    # weights 10 GB but a transient 12 GB peak during a run -> footprint = 12 GB.
    class M:
        def __init__(self): self._a = 0; self._p = 0
        def reset_peak(self): self._p = self._a
        def allocated(self): return self._a
        def max_allocated(self): return self._p
    m = M()

    def load():
        m._a = 10_000_000_000; m._p = 10_000_000_000; return "model"

    def run(model):
        m._p = 12_000_000_000        # activation high-water mark

    model, fp = measure_footprint(load, run, meter=m)
    assert model == "model"
    assert fp["vram_bytes"] == 12_000_000_000


def test_measured_capacity_autosizes_device():
    # No fixed device, no device_config: the default budget is a tiny 12 GB, but the
    # peer REPORTS a real 40 GB device. Measured capacity must auto-size the device so
    # a 30 GB unit fits, instead of being wrongly rejected against the 12 GB guess.
    class MeteredPeer:
        host_id = "node_d"; device_id = "node_d/gpu0"
        def __init__(self):
            self.calls = []
            self._unit = Unit("big", {"vram_bytes": 30}, priority=20,
                              residency=Residency.UNPINNED)
        def units(self): return {"big": self._unit}
        def placements(self): return []
        def device_memory(self): return {"vram_bytes": 38}
        def device_capacity(self): return {"vram_bytes": 40}
        def warm(self, kind, device=None, budget=None): self.calls.append(("warm", kind))
        def evict(self, kind): self.calls.append(("evict", kind))

    peer = MeteredPeer()
    broker = HostBroker(devices=None, peers=[peer], clock=lambda: 1000.0,
                        default_capacity={"vram_bytes": 12, "reserved": 0})
    dev = broker.admit(Request("r1", "big", created_at=1000))
    assert dev == "node_d/gpu0"
    assert ("warm", "big") in peer.calls


def test_hosted_backends_are_configured_not_discovered():
    """Nothing on the host reports a vendor endpoint, so a hosted device can only
    come from configuration — and it must appear alongside the discovered GPUs
    rather than instead of them."""
    from livestack_node.hostbroker import HostBroker
    b = HostBroker(device_config={
        "gpu0": {"vram_bytes": 24_000_000_000, "reserved": 2_000_000_000},
        "qwen-sg": {"hosted": True, "concurrency": 8, "cost_bias": -1.0,
                    "labels": {"region": "apac-sg"}},
    })
    devs = {d.id: d for d in b._resolve_devices({"gpu0": "node_d"})}
    assert set(devs) == {"gpu0", "qwen-sg"}
    assert devs["gpu0"].hosted is False
    q = devs["qwen-sg"]
    assert q.hosted and q.cost_bias == -1.0
    assert q.capacity == {"concurrency": 8.0}
    assert q.labels["region"] == "apac-sg"
    assert q.available is True

    # Health gates it without touching config: mark it down and it stops being
    # offered, which is the whole fallback story.
    b.hosted_available["qwen-sg"] = False
    devs2 = {d.id: d for d in b._resolve_devices({"gpu0": "node_d"})}
    assert devs2["qwen-sg"].available is False


def test_a_held_device_is_never_planned_on():
    from livestack_node.hostbroker import HostBroker
    b = HostBroker(device_config={"gpu1": {"hold": "histo training"}},
                   default_capacity={"vram_bytes": 24_000_000_000, "reserved": 0})
    found = {"gpu0": "node_d", "gpu1": "node_d"}
    assert {d.id for d in b._resolve_devices(found)} == {"gpu0"}
    b.set_device_hold("gpu0", "reserved")
    assert b._resolve_devices(found) == []
    b.set_device_hold("gpu0", None)
    assert {d.id for d in b._resolve_devices(found)} == {"gpu0"}


class _LeakyPeer:
    """A node that has evicted everything and still holds the card — the exact
    shape of the 2026-08-04 outage."""
    def __init__(self, base="http://leaky", leak=True):
        self.base = base
        self._leak = {"unexplained_bytes": 14_700_000_000,
                      "reclaimable_bytes": 14_700_000_000} if leak else None
        self.reclaims = 0

    @property
    def leak(self):
        return self._leak

    def reclaim(self):
        self.reclaims += 1
        freed = int(self._leak["reclaimable_bytes"]) if self._leak else 0
        self._leak = None                       # the pool came back
        return {"freed_bytes": freed}


def test_a_leaking_peer_is_asked_to_return_its_pool():
    """Detection alone could not fix the outage: Harmony's only lever is evicting
    units, and the leaked memory belonged to no unit. Reclaim is the lever."""
    from livestack_node.hostbroker import HostBroker
    b = HostBroker()
    peer = _LeakyPeer()
    b.register_peer(peer)

    acted = b.sweep_leaks(now=1000.0)
    assert peer.reclaims == 1
    assert acted[0]["freed_bytes"] == 14_700_000_000
    assert acted[0]["unexplained_bytes"] == 14_700_000_000


def test_a_healthy_peer_is_left_alone():
    """Reclaim touches the GPU executor. A sweep that fires on healthy nodes
    would contend with real work every cycle."""
    from livestack_node.hostbroker import HostBroker
    b = HostBroker()
    peer = _LeakyPeer(leak=False)
    b.register_peer(peer)
    assert b.sweep_leaks(now=1000.0) == []
    assert peer.reclaims == 0


def test_reclaim_is_throttled_per_peer():
    """A node whose pool does not come back is reporting a real leak, not a
    stale cache — worth a log line, not a tight retry loop."""
    from livestack_node.hostbroker import HostBroker
    b = HostBroker()
    b.reclaim_interval_s = 120.0
    peer = _LeakyPeer()
    peer._leak_sticky = True

    b.register_peer(peer)
    b.sweep_leaks(now=1000.0)
    peer._leak = {"unexplained_bytes": 14_700_000_000, "reclaimable_bytes": 0}  # still leaking
    b.sweep_leaks(now=1060.0)          # inside the window
    assert peer.reclaims == 1, "must not hammer the GPU executor"
    b.sweep_leaks(now=1200.0)          # past it
    assert peer.reclaims == 2


def test_a_lever_that_returns_nothing_is_pulled_less_and_less():
    """Some leaked VRAM cannot be returned by the node it is asked of — bytes
    stuck in a segment that a live block pins. Against that, a fixed 120 s retry
    is an infinite loop with a log line in it: 265 identical `freed=0.0GB` lines
    in 14 h on node-a, 2026-09-08."""
    from livestack_node.hostbroker import HostBroker
    b = HostBroker()
    b.reclaim_interval_s = 120.0
    peer = _LeakyPeer()
    # A pool that cannot come back: the leak never changes and nothing is freed.
    peer._leak = {"unexplained_bytes": 3_400_000_000, "reclaimable_bytes": 0,
                  "fragmented_bytes": 3_390_000_000}
    peer.reclaim = lambda: {"freed_bytes": 0}
    b.register_peer(peer)

    t = 1000.0
    pulls = 0
    for _ in range(200):               # ~14 h of 5 s reconcile ticks, compressed
        t += 120.0
        if b.sweep_leaks(now=t):
            pulls += 1
    # A fixed clock would have pulled it 200 times.
    assert pulls < 15, f"still hammering a lever that cannot work ({pulls} pulls)"
    assert b._reclaim_backoff["http://leaky"] >= 3600


def test_the_backoff_resets_the_moment_the_picture_changes():
    """Backing off must not mean going deaf. More leaked, or some returned, is
    new information and the next sweep should act on it immediately."""
    from livestack_node.hostbroker import HostBroker
    b = HostBroker()
    b.reclaim_interval_s = 120.0
    peer = _LeakyPeer()
    peer._leak = {"unexplained_bytes": 3_400_000_000, "reclaimable_bytes": 0}
    peer.reclaim = lambda: {"freed_bytes": 0}
    b.register_peer(peer)

    t = 1000.0
    for _ in range(6):
        t += 4000.0
        b.sweep_leaks(now=t)
    assert b._reclaim_backoff["http://leaky"] > 120.0

    peer._leak = {"unexplained_bytes": 9_000_000_000, "reclaimable_bytes": 0}
    t += b._reclaim_backoff["http://leaky"] + 1
    b.sweep_leaks(now=t)
    assert b._reclaim_backoff["http://leaky"] == 120.0


def test_one_peer_failing_does_not_stop_the_sweep():
    from livestack_node.hostbroker import HostBroker

    class _Broken(_LeakyPeer):
        def reclaim(self):
            raise RuntimeError("connection refused")

    b = HostBroker()
    broken, ok = _Broken(base="http://broken"), _LeakyPeer(base="http://ok")
    b.register_peer(broken)
    b.register_peer(ok)
    acted = b.sweep_leaks(now=1000.0)
    assert ok.reclaims == 1, "a dead peer must not block its neighbours"
    assert [a["peer"] for a in acted] == ["http://ok"]


# --- hosted BUILD hosts (the peerless case) ---------------------------------
# A build host is a hosted device with a concurrency ceiling; no peer speaks
# for it, so the broker's own unit config + lease ledger are the whole story.

def make_build_broker(device_config, clock=None):
    return HostBroker(device_config=device_config,
                      extra_units={"build": Unit("build", {}, priority=20)},
                      clock=clock or (lambda: 1000.0))


def test_admit_build_on_a_peerless_broker():
    """Zero peers: the kind comes from config, the device comes from config,
    and the grant must still land — that is the whole BUILD-host case."""
    b = make_build_broker({"buildhost-a": {"hosted": True, "concurrency": 1,
                                           "cost_bias": 0,
                                           "labels": {"arch": "linux/amd64"}}})
    assert b.admit(Request("r1", "build", created_at=1000)) == "buildhost-a"


def test_selector_picks_the_matching_arch():
    b = make_build_broker({
        "buildhost-amd": {"hosted": True, "concurrency": 1,
                          "labels": {"arch": "linux/amd64"}},
        "buildhost-arm": {"hosted": True, "concurrency": 1,
                          "labels": {"arch": "linux/arm64"}},
    })
    dev = b.admit(Request("r1", "build", created_at=1000,
                          selector={"arch": "linux/arm64"}))
    assert dev == "buildhost-arm"


def test_cheaper_hosted_device_wins():
    # Sorted order puts buildhost-a first; the grant must still go to b, or the
    # ordering is accidental rather than the bias.
    b = make_build_broker({
        "buildhost-a": {"hosted": True, "concurrency": 1, "cost_bias": 2},
        "buildhost-b": {"hosted": True, "concurrency": 1, "cost_bias": 0},
    })
    assert b.admit(Request("r1", "build", created_at=1000)) == "buildhost-b"


def test_an_unhealthy_device_is_skipped():
    b = make_build_broker({
        "buildhost-a": {"hosted": True, "concurrency": 1, "cost_bias": 0},
        "buildhost-b": {"hosted": True, "concurrency": 1, "cost_bias": 2},
    })
    b.set_hosted_available("buildhost-a", False)
    assert b.admit(Request("r1", "build", created_at=1000)) == "buildhost-b"


def test_concurrency_ceiling_until_release():
    """concurrency: 1 means ONE build at a time. The second admit must defer
    until the first lease is released — this is why the ledger exists."""
    b = make_build_broker({"buildhost-a": {"hosted": True, "concurrency": 1}})
    lease = b.hosted_checkout("buildhost-a", "build", "ci", now=1000)
    assert b.admit(Request("r1", "build", created_at=1000)) is None
    assert b.hosted_release(lease) is True
    assert b.admit(Request("r2", "build", created_at=1000)) == "buildhost-a"


def test_a_lease_older_than_the_ttl_stops_counting():
    """A leaseholder that died mid-build cannot release; the TTL is how its
    slot comes back on its own."""
    t = [1000.0]
    b = make_build_broker({"buildhost-a": {"hosted": True, "concurrency": 1}},
                          clock=lambda: t[0])
    b.hosted_lease_ttl_s = 120.0
    b.hosted_checkout("buildhost-a", "build", "ci", now=t[0])
    assert b.admit(Request("r1", "build", created_at=t[0])) is None
    t[0] += 121.0                        # past the TTL, no heartbeat
    assert b.admit(Request("r2", "build", created_at=t[0])) == "buildhost-a"


def test_a_heartbeat_keeps_the_lease_alive():
    t = [1000.0]
    b = make_build_broker({"buildhost-a": {"hosted": True, "concurrency": 1}},
                          clock=lambda: t[0])
    b.hosted_lease_ttl_s = 120.0
    lease = b.hosted_checkout("buildhost-a", "build", "ci", now=t[0])
    t[0] += 100.0
    assert b.hosted_heartbeat(lease, now=t[0]) is True
    t[0] += 100.0                        # 200 s old, but refreshed at 100
    assert b.admit(Request("r1", "build", created_at=t[0])) is None
    t[0] += 121.0                        # nothing since 1100 -> expired
    assert b.admit(Request("r2", "build", created_at=t[0])) == "buildhost-a"
    assert b.hosted_heartbeat("nope") is False


# ---------------------------------------------------------------------------
# Phase 1 of `_plans/fleet-broker.md`: the fleet broker, observe-only.
# ---------------------------------------------------------------------------

import time as _time

from livestack_node.hostbroker import peer_key as _peer_key
from livestack_node.membership import MembershipPolicy as _MPolicy
from livestack_node.planner import Device as _Device, Placement as _Placement
from livestack_node.planner import Residency as _Residency, Unit as _Unit


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt


class _FleetPeer:
    """A node whose reachability, cost and reported load the test controls."""

    def __init__(self, base, host="h", device="h/gpu0", kind="asr",
                 units_delay=0.0, ready=True, load=None, resident=True,
                 busy=False, report=None, node_id=None):
        self.base = base
        self.host_id = host
        self.device_id = device
        self._kind = kind
        self._unit = _Unit(kind, {"vram_bytes": 4}, priority=10,
                           residency=_Residency.UNPINNED)
        self.up = True
        self.resident = resident
        self.units_delay = units_delay
        self.ready = ready
        self._load = load
        self.busy = busy
        self.node_id = node_id
        self._report = report
        self.warmed, self.evicted = [], []

    def units(self):
        if self.units_delay:
            _time.sleep(self.units_delay)
        if not self.up:
            raise ConnectionError("Connection refused")
        return {self._kind: self._unit}

    def placements(self):
        return ([_Placement(self._kind, self.device_id, busy=self.busy)]
                if self.resident else [])

    def report(self):
        # A Peer NEED NOT implement this; the peers in the older tests do not,
        # which is the case that must keep working.
        if self._report is None:
            raise AttributeError("report")
        return dict(self._report)

    def device_memory(self):
        return None

    def device_capacity(self):
        return None

    def capability(self):
        if not self.up:
            raise ConnectionError("Connection refused")
        out = {"kind": self._kind, "host_id": self.host_id,
               "device_id": self.device_id, "units": [self._kind],
               "ready": self.ready, "detail": "resident" if self.ready else "cold",
               "labels": {"arch": "cuda"}}
        if self._load is not None:
            out["load"] = self._load
        return out

    def warm(self, kind, device=None, budget=None):
        self.warmed.append(kind)

    def evict(self, kind):
        self.evicted.append(kind)


def _fleet_broker(peers, **kw):
    return HostBroker(devices=None, peers=peers, clock=_time.monotonic,
                      membership=_MPolicy(suspect_after_s=60, mia_after_s=900),
                      **kw)


def test_observe_only_plans_but_dispatches_nothing():
    """The whole safety property: one card, one master. A fleet broker pointed
    at remote nodes must not fight the host brokers that own them — and the
    plan is still the product, so it is computed and returned, just not sent."""
    cold = _FleetPeer("http://a/livestack", kind="asr", resident=False)
    cold._unit = _Unit("asr", {"vram_bytes": 4}, priority=10,
                       residency=_Residency.HARD_PIN)

    observer = _fleet_broker([cold], dispatch=False)
    p = observer.plan_and_apply([])
    assert p.of(Load), "the plan is still the product of a fleet broker"
    assert cold.warmed == [] and cold.evicted == [], "observe-only dispatched"

    # The same fixture under the default flag DOES dispatch, so the difference
    # is the flag and not the setup.
    applier = _fleet_broker([cold])
    applier.plan_and_apply([])
    assert cold.warmed == ["asr"]


def test_probe_ms_measures_the_snapshot_it_already_pays_for():
    slow = _FleetPeer("http://slow/livestack", host="far", device="far/gpu0",
                      units_delay=0.05)
    fast = _FleetPeer("http://fast/livestack", host="near", device="near/gpu0")
    b = _fleet_broker([slow, fast], dispatch=False)
    b.snapshot([])
    assert b.probe_ms["http://slow/livestack"] >= 50
    assert b.probe_ms["http://fast/livestack"] < 50


def test_probe_ms_is_an_ewma_that_converges():
    p = _FleetPeer("http://p/livestack")
    b = _fleet_broker([p], dispatch=False)
    b._record_probe_ms("k", 1000.0)
    assert b.probe_ms["k"] == 1000.0
    for _ in range(50):
        b._record_probe_ms("k", 10.0)
    assert 9.9 <= b.probe_ms["k"] <= 11.0, b.probe_ms["k"]


def test_the_fleet_view_groups_by_host_and_carries_load():
    a = _FleetPeer("http://a/livestack", host="node-d", device="node-d/aaaa",
                   load={"in_flight": 0, "pressure": 0.51, "in_flight_source": "server",
                         "device": {"capacity": 25296044032, "free": 12345678901}})
    b = _FleetPeer("http://b/livestack", host="node-a",
                   device="node-a/bbbb")
    br = _fleet_broker([a, b], dispatch=False)
    br.snapshot([])
    view = br.fleet_view()

    assert view["dispatch"] is False
    assert view["peers"] == 2
    assert sorted(view["hosts"]) == ["node-a", "node-d"]
    row = view["hosts"]["node-d"]["nodes"][0]
    assert row["state"] == "fresh"
    assert row["ready"] is True
    assert row["device_id"] == "node-d/aaaa"
    assert row["load"]["pressure"] == 0.51
    assert row["device_mem"]["free"] == 12345678901
    assert "probe_ms" in row
    assert row["units"][0]["kind"] == "asr"
    # b reports no load at all, and absent must stay absent: a consumer reads it
    # as NO OPINION, never as idle.
    assert "load" not in view["hosts"]["node-a"]["nodes"][0]


def test_the_fleet_view_says_which_unit_is_resident_and_which_is_working():
    """`load.resident_units` is a COUNT. A count cannot answer the question the
    view exists to answer — what is on this card right now — and a page built on
    it can only draw a number where the models should be."""
    working = _FleetPeer("http://a/livestack", host="node-d", kind="asr",
                         device="node-d/aaaa", busy=True)
    cold = _FleetPeer("http://b/livestack", host="node-d", kind="qwen",
                      device="node-d/aaaa", resident=False)
    br = _fleet_broker([working, cold], dispatch=False)
    br.snapshot([])
    rows = {r["peer"]: r for r in br.fleet_view()["hosts"]["node-d"]["nodes"]}

    asr = rows["http://a/livestack"]["units"][0]
    assert (asr["kind"], asr["resident"], asr["busy"]) == ("asr", True, True)
    qwen = rows["http://b/livestack"]["units"][0]
    assert (qwen["kind"], qwen["resident"], qwen["busy"]) == ("qwen", False, False)


def test_the_fleet_view_carries_what_a_node_holds_beyond_its_card():
    """A card's free bytes never say WHO filled it, and nothing said what a node
    occupies in host RAM — so a machine swapping under a CPU-heavy node read as
    empty. Both are the node's own report, passed through with its age."""
    p = _FleetPeer("http://a/livestack", host="node-d", device="node-d/aaaa",
                   report={"host_mem": {"total_bytes": 64 * 2**30,
                                        "available_bytes": 8 * 2**30,
                                        "process_rss_bytes": 12 * 2**30},
                           "process_mem": {"allocated_bytes": 5 * 2**30,
                                           "reserved_bytes": 6 * 2**30,
                                           "reclaimable_bytes": 2**30},
                           "leak": {"unexplained_bytes": 14 * 2**30}})
    br = _fleet_broker([p], dispatch=False)
    br.snapshot([])
    row = br.fleet_view()["hosts"]["node-d"]["nodes"][0]

    assert row["host_mem"]["available_bytes"] == 8 * 2**30
    assert row["process_mem"]["reserved_bytes"] == 6 * 2**30
    assert row["leak"]["unexplained_bytes"] == 14 * 2**30
    # Ages the SNAPSHOT, not the roster: an announce refreshes `unseen_seconds`
    # while the node itself has not been read since. A reader that cannot tell
    # them apart shows a wedged node's last residence as current.
    assert row["snapshot_age_s"] < 5


def test_a_peer_that_reports_nothing_about_itself_is_still_a_full_row():
    """`report()` is optional on the Peer protocol. A node too old to answer it
    must lose the extra fields and nothing else."""
    p = _FleetPeer("http://a/livestack", host="node-d", device="node-d/aaaa")
    br = _fleet_broker([p], dispatch=False)
    br.snapshot([])
    row = br.fleet_view()["hosts"]["node-d"]["nodes"][0]

    assert "host_mem" not in row and "process_mem" not in row
    assert row["units"][0]["resident"] is True
    assert "snapshot_age_s" in row


def test_one_process_reached_twice_is_counted_once():
    """A broker seeded with http://127.0.0.1:8766 and announced to as
    http://100.64.215.1:8766 held TWO peers for ONE server and counted its units
    twice: one polytts became two resident voxcpm, two polyasr became three asr,
    and the planner modelled 35 GB of units on a 24 GB card. Measured on
    node-a 2026-09-08, where it had been true for days."""
    seed = _FleetPeer("http://127.0.0.1:8766/livestack", host="h", kind="asr",
                      device="h/aaaa", node_id="h:8766")
    announced = _FleetPeer("http://10.0.0.1:8766/livestack", host="h", kind="asr",
                           device="h/aaaa", node_id="h:8766")
    br = _fleet_broker([seed], dispatch=False)
    br.register_peer(announced)          # the node reports for duty
    world = br.snapshot([])

    assert len(world.placements) == 1, "one process, one resident copy"
    assert len(br.peer_units) == 1
    # The address the NODE stated wins; the operator's guess becomes its alias.
    assert br.peer_alias == {"http://127.0.0.1:8766/livestack":
                             "http://10.0.0.1:8766/livestack"}
    rows = {r["peer"]: r for r in br.membership_snapshot()}
    assert rows["http://127.0.0.1:8766/livestack"]["alias_of"] == \
        "http://10.0.0.1:8766/livestack"
    # ...and it is still a ROW. A seed is an operator saying this ought to
    # exist; aliasing it must not be a quiet way of pruning one.
    assert len(rows) == 2


def test_a_duplicate_that_fails_its_probe_is_still_a_duplicate():
    """The de-duplication ran only on a SUCCESSFUL probe, because it read
    `node_id` off the answer. When one of the two addresses for a node failed —
    and a node's facade blocks while it serves, so a busy node is exactly when
    it fails — the unreachable branch added that address's REMEMBERED
    placements and skipped the check, while the live address added the same
    node's real ones. One process, counted twice.

    Measured on node-a 2026-09-18: `llm_small` and `ocr_ovis2` each
    appeared twice on one 24 GB card, so the planner could not fit the 15.3 GB
    27B and answered every request for it with "could not place it on any
    device". Every scene plan in the feed failed for an hour.
    """
    seed = _FleetPeer("http://127.0.0.1:8766/livestack", host="h", kind="asr",
                      device="h/aaaa", node_id="h:8766")
    announced = _FleetPeer("http://10.0.0.1:8766/livestack", host="h", kind="asr",
                           device="h/aaaa", node_id="h:8766")
    br = _fleet_broker([seed], dispatch=False)
    br.register_peer(announced)
    # One good cycle, so both addresses have stated who they are.
    assert len(br.snapshot([]).placements) == 1

    # Now the winner stops answering — busy, not gone.
    announced.up = False
    world = br.snapshot([])
    assert len(world.placements) == 1, "a flaky probe must not double the card"


def test_a_node_that_holds_nothing_does_not_re_assert_another_nodes_copy():
    """Sticky residency is per NODE, not per (kind, device).

    Two LLM nodes on this host read ONE units file, so both DECLARE
    `llm_small` while only one holds it. The stickiness was keyed by
    `(kind, device)` and gated on "does this peer serve the kind", so the node
    holding nothing re-asserted the other node's copy — on the other node's
    card. Measured on node-a 2026-09-18: `llm_small` and `ocr_ovis2`
    each counted twice on one 24 GB card, the 15.3 GB 27B would not fit beside
    the phantoms, and every scene plan in the feed failed with
    `AI_APICallError: Service Unavailable`.
    """
    holder = _FleetPeer("http://h:8188/livestack", host="h", kind="llm_small",
                        device="h/card1", node_id="h:8188", resident=True)
    idle = _FleetPeer("http://h:8190/livestack", host="h", kind="llm_small",
                      device="h/card0", node_id="h:8190", resident=False)
    br = _fleet_broker([holder, idle], dispatch=False)

    first = br.snapshot([])
    assert len(first.placements) == 1, "only one node holds it"
    # A second cycle is where the memory speaks: the idle node declares the
    # same kind, and must not inherit the holder's copy.
    second = br.snapshot([])
    assert [(pl.kind, pl.device_id) for pl in second.placements] == [("llm_small", "h/card1")]


def test_the_holder_still_keeps_its_own_copy_through_a_blink():
    # The other half: stickiness must still work for the node that HAS it, or
    # a busy node's 2-second health probe evicts a 21.7 GB model on a blink.
    holder = _FleetPeer("http://h:8188/livestack", host="h", kind="llm_small",
                        device="h/card1", node_id="h:8188", resident=True)
    br = _fleet_broker([holder], dispatch=False)
    assert len(br.snapshot([]).placements) == 1
    holder.resident = False                      # busy, not evicted
    assert len(br.snapshot([]).placements) == 1


def test_two_real_nodes_on_one_card_are_still_two():
    """The de-duplication must not collapse the case it looks like: two polyasr
    processes genuinely sharing card 0 are two nodes, two resident copies, and
    two rows — which is exactly what the fleet map showed and what led here."""
    a = _FleetPeer("http://h:8766/livestack", host="h", kind="asr",
                   device="h/aaaa", node_id="h:8766")
    b = _FleetPeer("http://h:8767/livestack", host="h-b", kind="asr",
                   device="h/aaaa", node_id="h:8767")
    br = _fleet_broker([a, b], dispatch=False)
    world = br.snapshot([])

    assert len(world.placements) == 2
    assert br.peer_alias == {}


def test_a_node_that_states_no_identity_is_not_de_duplicated():
    """No node_id means no claim about which process this is, and a broker must
    not invent one: a guess that two URLs are one server drops a real node."""
    a = _FleetPeer("http://127.0.0.1:8766/livestack", host="h", device="h/aaaa")
    b = _FleetPeer("http://10.0.0.1:8766/livestack", host="h", device="h/aaaa")
    br = _fleet_broker([a, b], dispatch=False)
    br.snapshot([])
    assert br.peer_alias == {}


def test_an_unreachable_peer_is_a_row_not_a_gap():
    """A view that omits what it cannot reach can only report health, which is
    not what anyone opens it to find out."""
    gone = _FleetPeer("http://gone/livestack", host="node-d")
    gone.up = False
    br = _fleet_broker([gone], dispatch=False)
    br.snapshot([])
    view = br.fleet_view()
    rows = [r for h in view["hosts"].values() for r in h["nodes"]]
    assert len(rows) == 1
    assert rows[0]["peer"] == "http://gone/livestack"
    assert "unseen_seconds" in rows[0]


def test_the_capability_cache_bounds_what_a_poll_surface_costs():
    """`/fleet` is polled. Without a TTL a 1 Hz UI would probe every node in the
    fleet every second, and a probe to Nanjing costs 0.5-1.5 s."""
    calls = []
    p = _FleetPeer("http://p/livestack")
    real = p.capability
    p.capability = lambda: (calls.append(1), real())[1]
    br = _fleet_broker([p], dispatch=False)
    br.capability_ttl_s = 100
    br.snapshot([])
    for _ in range(20):
        br.fleet_view()
    assert len(calls) == 1, f"probed {len(calls)} times for 20 polls"


def test_a_membership_transition_emits_one_ledger_record_not_one_per_tick(tmp_path):
    """A per-tick emitter is how a 92,089-line log happened. Riding the same
    edge the log line rides makes 'once per transition' structural."""
    led = JsonlLedger(str(tmp_path / "fleet.jsonl"))
    gone = _FleetPeer("http://gone/livestack", host="h")
    br = HostBroker(devices=None, peers=[gone], clock=_time.monotonic,
                    membership=_MPolicy(suspect_after_s=0.01, mia_after_s=900),
                    dispatch=False, ledger=led, emitter="fleet-broker",
                    emitter_id="node-a:8801")
    br.snapshot([])                        # fresh
    gone.up = False
    _time.sleep(0.02)
    for _ in range(50):                    # 50 reconcile ticks with it down
        br.roster.tick()

    recs = led.read()
    observes = [r for r in recs if r["decision"] == "observe"]
    assert len(observes) == 1, f"{len(observes)} records for one transition"
    r = observes[0]
    assert r["emitter"] == "fleet-broker"
    assert r["emitter_id"] == "node-a:8801"
    assert r["candidates"][0]["state"] == "suspect"
    assert "fresh -> suspect" in r["candidates"][0]["reason"]
    assert validate(r) == []


def test_a_plan_with_actions_emits_a_record_with_the_candidates_around_it(tmp_path):
    """`[hostbroker] evict llm@...: relieve measured over-budget pressure` says
    what happened and never said what else was possible, so a reader could not
    tell a correct eviction from a wrong one. The reason string was already
    good; the candidate rows are what was missing."""
    led = JsonlLedger(str(tmp_path / "host.jsonl"))
    peer = _FleetPeer("http://a/livestack", kind="asr", resident=False)
    peer._unit = _Unit("asr", {"vram_bytes": 4}, priority=10,
                       residency=_Residency.HARD_PIN)
    br = HostBroker(devices=[_Device("h/gpu0", "h", capacity={"vram_bytes": 24})],
                    peers=[peer], clock=_time.monotonic, ledger=led,
                    emitter_id="h:8799")
    br.plan_and_apply([])

    recs = [r for r in led.read() if r["decision"] in ("load", "evict", "grant")]
    assert recs, "a plan with actions emitted nothing"
    r = recs[0]
    assert r["emitter"] == "host-broker"
    assert r["chosen"] == "asr"
    assert r["reason"]
    assert all(c["reason"] for c in r["candidates"])
    assert validate(r) == []


def test_a_plan_with_no_actions_emits_nothing(tmp_path):
    """Rate is bounded by the plan, not by the clock — a reconcile tick that
    decides nothing must write nothing."""
    led = JsonlLedger(str(tmp_path / "host.jsonl"))
    peer = _FleetPeer("http://a/livestack", kind="asr")
    br = HostBroker(devices=[_Device("h/gpu0", "h", capacity={"vram_bytes": 24})],
                    peers=[peer], clock=_time.monotonic, ledger=led)
    for _ in range(20):
        br.plan_and_apply([])
    assert [r for r in led.read() if r["decision"] != "observe"] == []


def test_a_grant_now_carries_a_reason():
    """Every other action already had one. A grant did not, so the ledger could
    record WHAT was admitted and never why."""
    peer = _FleetPeer("http://a/livestack", kind="asr")
    br = HostBroker(devices=[_Device("h/gpu0", "h", capacity={"vram_bytes": 24})],
                    peers=[peer], clock=_time.monotonic)
    p = br.plan_and_apply([Request("r1", "asr", created_at=0)])
    grants = p.of(Grant)
    assert grants and grants[0].reason in ("resident", "loaded on demand")


def test_observe_only_does_not_reclaim_either():
    """Reclaim is a WRITE to another process's allocator. It is not a warm or an
    evict, which is exactly why it is the exception that gets forgotten —
    "observe-only" reads as being about the planner."""
    class _Leaky(_FleetPeer):
        leak = {"unexplained_bytes": 14_700_000_000}

        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.reclaims = 0

        def reclaim(self):
            self.reclaims += 1
            return {"freed_bytes": 0}

    p = _Leaky("http://leaky/livestack")
    assert _fleet_broker([p], dispatch=False).sweep_leaks() == []
    assert p.reclaims == 0
    _fleet_broker([p]).sweep_leaks()
    assert p.reclaims == 1, "a HOST broker must still reclaim its own host"


def test_a_dead_peer_is_not_asked_to_reclaim_every_tick():
    """Found live on 2026-09-05: `RestPeer.leak` is a property that GETs
    /residence, so on a down peer it raised BEFORE `_last_reclaim` was stamped
    and the throttle was never armed. One "reclaim failed" line per reconcile
    tick, forever — ~17k lines a day for one dead chipgen. The 92,089-line shape
    membership was built to end, on a path membership did not cover."""
    class _Angry(_FleetPeer):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.touches = 0

        @property
        def leak(self):
            self.touches += 1
            raise ConnectionError("Connection refused")

    clock = Clock(1000.0)
    p = _Angry("http://dead/livestack")
    p.up = False
    br = HostBroker(devices=None, peers=[p], clock=clock,
                    membership=_MPolicy(suspect_after_s=45, mia_after_s=600))
    for _ in range(120):                # 120 reconcile ticks, 5 s apart
        br.snapshot([])                 # marks it probed -> suspect -> mia
        br.sweep_leaks(now=clock.t)
        clock.advance(5)
    # One attempt while it was still `fresh` is legitimate — that is the probe
    # that discovers it is gone. What must not happen is 120 of them.
    assert p.touches <= 1, (
        f"asked a peer membership already calls absent to reclaim {p.touches} times")


# -- Phase 2a: the links matrix ----------------------------------------------

def test_links_are_measured_per_host_and_keyed_by_the_remotes_own_id(monkeypatch):
    """`probe_ms` is a STAR — distance from where this broker sits. A client in
    Nanjing must not be ranked by Vaughan's view of Nanjing, so each host
    measures its own row and the fleet broker collects them."""
    seen = []

    def fake_http(url, body=None, timeout=5):
        seen.append(url)
        if "slow" in url:
            _time.sleep(0.05)
            return {"host_id": "node-d", "peers": [],
                    "links": {"node-b": 515.0}}
        return {"host_id": "node-b", "peers": [], "links": {}}

    monkeypatch.setattr("livestack_node.hostbroker._http", fake_http)
    br = _fleet_broker([], dispatch=False)
    br.host_id = "node-a"
    br.link_peers = ["http://slow:8799", "http://near:8799"]
    br.measure_links()

    assert all(u.endswith("/peers") for u in seen), \
        "collection must use the CHEAP endpoint, not /status"
    assert br.link_ms["node-d"] >= 50
    assert br.link_ms["node-b"] < 50
    # The remote's OWN row comes back with it: one GET buys the timing and its
    # slice of the matrix.
    assert br.peer_links["node-d"] == {"node-b": 515.0}

    matrix = br.links_view()
    assert matrix["node-a"]["node-d"] >= 50
    assert matrix["node-d"]["node-b"] == 515.0


def test_a_link_that_cannot_be_measured_is_left_alone_not_zeroed(monkeypatch):
    """No opinion is the correct answer for a pair we failed to measure. A zero
    would read as 'adjacent', which is the direction that sends work across an
    ocean."""
    def angry(url, body=None, timeout=5):
        raise ConnectionError("Connection refused")

    monkeypatch.setattr("livestack_node.hostbroker._http", angry)
    br = _fleet_broker([], dispatch=False)
    br.link_peers = ["http://gone:8799"]
    assert br.measure_links() == {}
    assert br.links_view() == {}


def test_an_operator_can_name_a_host_whose_broker_is_too_old_to_say(monkeypatch):
    monkeypatch.setattr("livestack_node.hostbroker._http",
                        lambda url, body=None, timeout=5: {"peers": []})
    br = _fleet_broker([], dispatch=False)
    br.link_peers = ["node-d=http://100.64.241.1:8799"]
    br.measure_links()
    assert "node-d" in br.link_ms, \
        "without a name the matrix keys by URL and vantage=host:<id> never resolves"


def test_the_fleet_view_carries_each_hosts_own_link_row(monkeypatch):
    monkeypatch.setattr(
        "livestack_node.hostbroker._http",
        lambda url, body=None, timeout=5: {
            "host_id": "node-d", "peers": [],
            "links": {"node-a": 540.0}})
    p = _FleetPeer("http://n/livestack", host="node-a",
                   device="node-a/aaaa")
    br = _fleet_broker([p], dispatch=False)
    br.host_id = "node-a"
    br.link_peers = ["http://100.64.241.1:8799"]
    br.snapshot([])
    br.measure_links()
    view = br.fleet_view()
    assert view["vantage_host"] == "node-a"
    assert "node-d" in view["hosts"]["node-a"]["links"]


def test_an_observe_only_plan_says_it_was_not_dispatched(tmp_path):
    """Found reading the live ledger: a fleet broker computes plans constantly
    and dispatches none of them, so its records were indistinguishable from a
    host broker's — a reader would have counted evictions that never happened.
    The ledger's whole value is being able to trust what it says happened."""
    led = JsonlLedger(str(tmp_path / "f.jsonl"))
    peer = _FleetPeer("http://a/livestack", kind="asr", resident=False)
    peer._unit = _Unit("asr", {"vram_bytes": 4}, priority=10,
                       residency=_Residency.HARD_PIN)
    br = HostBroker(devices=[_Device("h/gpu0", "h", capacity={"vram_bytes": 24})],
                    peers=[peer], clock=_time.monotonic, ledger=led,
                    dispatch=False, emitter="fleet-broker", emitter_id="f:8801")
    br.plan_and_apply([])
    recs = [r for r in led.read() if r["decision"] == "load"]
    assert recs, "the plan is still recorded — it is the product"
    assert recs[0]["dispatched"] is False
    assert recs[0]["reason"].startswith("ADVISORY (observe-only, not dispatched)")
    assert peer.warmed == []
    assert validate(recs[0]) == []


def test_a_host_broker_records_its_plan_as_dispatched(tmp_path):
    led = JsonlLedger(str(tmp_path / "h.jsonl"))
    peer = _FleetPeer("http://a/livestack", kind="asr", resident=False)
    peer._unit = _Unit("asr", {"vram_bytes": 4}, priority=10,
                       residency=_Residency.HARD_PIN)
    br = HostBroker(devices=[_Device("h/gpu0", "h", capacity={"vram_bytes": 24})],
                    peers=[peer], clock=_time.monotonic, ledger=led)
    br.plan_and_apply([])
    recs = [r for r in led.read() if r["decision"] == "load"]
    assert recs[0]["dispatched"] is True
    assert not recs[0]["reason"].startswith("ADVISORY")
    assert peer.warmed == ["asr"]


def test_owner_usage_counts_live_leases_and_forgets_dead_ones():
    """The quota is computed over this ledger, so a lease nobody heartbeats
    must not keep counting: that would turn one caller's crash into an outage
    that outlives it, locking an account out of a fleet that is actually idle."""
    clock = Clock(1000.0)
    br = HostBroker(devices=None, peers=[], clock=clock)
    br.hosted_lease_ttl_s = 120
    a1 = br.hosted_checkout("dev", "align", "acct-a")
    br.hosted_checkout("dev", "align", "acct-a")
    br.hosted_checkout("dev", "align", "acct-b")
    assert br.owner_usage() == {"acct-a": 2, "acct-b": 1}

    # acct-a keeps ONE lease alive; the other and acct-b's go quiet.
    clock.advance(100)
    br.hosted_heartbeat(a1)
    clock.advance(100)
    assert br.owner_usage() == {"acct-a": 1}, "a dead lease must stop counting"

    br.hosted_release(a1)
    assert br.owner_usage() == {}


def test_demand_decays_and_reaches_the_planner():
    """The broker's demand tally is what makes residency follow the workload:
    every request seen counts, and the whole tally halves over a half-life so a
    burst long past stops deciding placements."""
    from livestack_node.hostbroker import HostBroker
    from livestack_node.planner import Request

    b = HostBroker(peers=[])
    b.demand_half_life_s = 100.0
    b._note_demand([Request("r1", "llm_title"), Request("r2", "llm_judge")], now=0.0)
    b._note_demand([Request("r3", "llm_title")], now=0.0)
    d = b.demand(0.0)
    assert d["llm_title"] == 2.0 and d["llm_judge"] == 1.0

    # One half-life later, with nothing new: everything is worth half as much.
    b._note_demand([], now=100.0)
    d = b.demand(100.0)
    assert abs(d["llm_title"] - 1.0) < 1e-6
    assert abs(d["llm_judge"] - 0.5) < 1e-6

    # Long enough and a kind nobody asks for drops out entirely, so it stops
    # costing anything to place something beside it.
    b._note_demand([], now=100.0 + 100 * 12)
    assert "llm_judge" not in b.demand()


# --- a dispatched load is remembered until it arrives -------------------------
# The real two-card shape: two nodes (one per GPU) read the SAME units file, so
# both declare every unit. A 27B takes minutes to load and reports not-resident
# throughout, so the next planning cycle saw no copy and warmed a SECOND one on
# the other card. Measured on a 2x3090 host as two 21.7 GB copies of one model.

class SlowPeer(FakePeer):
    """A node whose warm() takes minutes: it accepts the load and keeps
    reporting not-resident, exactly as vLLM does while weights stream in."""

    def warm(self, kind, device=None, budget=None):
        self.calls.append(("warm", kind))        # accepted, still not resident

    def arrive(self):
        self._resident = True


def _two_card_host():
    devs = [Device("gpu0", "node_d", capacity={"vram": 24}, reserved={"vram": 1}),
            Device("gpu1", "node_d", capacity={"vram": 24}, reserved={"vram": 1})]
    llm = Unit("llm_title", {"vram": 21}, priority=20,
               residency=Residency.SOFT_PIN, reload_cost=60)
    a = SlowPeer("node_d", "gpu0", llm)
    b = SlowPeer("node_d", "gpu1", llm)
    clock = {"t": 1000.0}
    broker = HostBroker(devs, [a, b], clock=lambda: clock["t"])
    return broker, a, b, clock


def test_a_slow_load_is_not_duplicated_on_the_other_card():
    broker, a, b, clock = _two_card_host()
    broker.plan_and_apply([])                       # soft-pin restore warms one
    warmed = [p for p in (a, b) if ("warm", "llm_title") in p.calls]
    assert len(warmed) == 1, "one copy should be warmed"

    # Minutes pass. It is STILL loading — not resident on any peer.
    for _ in range(3):
        clock["t"] += 60
        broker.plan_and_apply([])
    assert sum(p.calls.count(("warm", "llm_title")) for p in (a, b)) == 1, \
        "a load already in flight must not be warmed again, here or on the other card"


def test_a_request_during_a_slow_load_does_not_warm_a_second_copy():
    broker, a, b, clock = _two_card_host()
    broker.plan_and_apply([])
    clock["t"] += 30
    broker.plan_and_apply([Request("r1", "llm_title", created_at=clock["t"])])
    assert sum(p.calls.count(("warm", "llm_title")) for p in (a, b)) == 1


def test_the_ledger_clears_once_the_unit_arrives():
    broker, a, b, clock = _two_card_host()
    broker.plan_and_apply([])
    warmed = next(p for p in (a, b) if ("warm", "llm_title") in p.calls)
    warmed.arrive()
    clock["t"] += 30
    broker.plan_and_apply([])
    assert broker._in_flight == {}, "an arrived load is no longer in flight"
    assert sum(p.calls.count(("warm", "llm_title")) for p in (a, b)) == 1


def test_a_load_that_never_arrives_expires_and_is_retried():
    # The safety net: a load that dies silently must not reserve a card forever.
    broker, a, b, clock = _two_card_host()
    broker.in_flight_ttl_s = 120.0
    broker.plan_and_apply([])
    clock["t"] += 300                                # past the TTL, still absent
    broker.plan_and_apply([])
    assert sum(p.calls.count(("warm", "llm_title")) for p in (a, b)) == 2, \
        "an expired in-flight load should be placed again"


def _two_card_discovered_host():
    """As hostd runs it: devices are DISCOVERED from the peers, not configured.
    That is the path where a node going silent takes its card with it."""
    llm = Unit("llm_title", {"vram_bytes": 21}, priority=20,
               residency=Residency.SOFT_PIN, reload_cost=60)
    a = SlowPeer("node_d", "gpu0", llm)
    b = SlowPeer("node_d", "gpu1", llm)
    clock = {"t": 1000.0}
    broker = HostBroker(devices=None, peers=[a, b],
                        device_config={"gpu0": {"vram_bytes": 24, "reserved": 1},
                                       "gpu1": {"vram_bytes": 24, "reserved": 1}},
                        clock=lambda: clock["t"])
    return broker, a, b, clock


def test_a_node_that_goes_silent_while_loading_still_holds_its_card():
    # harmony-llm's facade BLOCKS during a cold load, so the node that is loading
    # drops out of discovery entirely. The in-flight record must keep both the
    # placement and its device alive, or the planner sees no copy anywhere and
    # warms a second one on the card that is still answering.
    broker, a, b, clock = _two_card_discovered_host()
    broker.plan_and_apply([])
    loading = next(p for p in (a, b) if ("warm", "llm_title") in p.calls)

    def dead(*_a, **_k):
        raise OSError("facade stopped answering")
    loading.units = dead
    loading.placements = dead

    for _ in range(3):
        clock["t"] += 60
        broker.plan_and_apply([])
    assert sum(p.calls.count(("warm", "llm_title")) for p in (a, b)) == 1, \
        "a silent, loading node must not have its work duplicated onto the live card"


def test_a_warm_that_times_out_is_still_remembered_as_in_flight():
    # `warm` has a 180s HTTP timeout and a 27B takes ~5 minutes, so the loads
    # most worth remembering are exactly the ones whose dispatch cannot confirm.
    # Recording only on success meant those were forgotten and duplicated.
    broker, a, b, clock = _two_card_host()

    for peer in (a, b):
        def boom(kind, device=None, budget=None, _p=peer):
            _p.calls.append(("warm", kind))
            raise TimeoutError("read timed out")
        peer.warm = boom

    broker.plan_and_apply([])
    assert broker._in_flight, "a dispatch that did not confirm is still in flight"
    for _ in range(3):
        clock["t"] += 60
        broker.plan_and_apply([])
    assert sum(p.calls.count(("warm", "llm_title")) for p in (a, b)) == 1


def _warm_answers(peer, exc):
    def warm(kind, device=None, budget=None):
        peer.calls.append(("warm", kind))
        raise exc
    peer.warm = warm


def _http_error(code):
    import io
    from livestack_node import transport
    return transport.HTTPError("http://n/livestack/model/warm", code, "err", {},
                               io.BytesIO(b'{"detail": "load failed"}'))


def test_a_warm_the_node_answers_with_a_failure_is_not_in_flight():
    """node-a 2026-11-01: sdxl_depth_int8's warm answered HTTP 500 at
    12:01:16 and the broker held GPU1 as 'loading' until the 900 s TTL ran out
    at 12:16:04. A response is the end of a synchronous warm, not a load in
    progress: the card must read free on the very next cycle."""
    broker, a, b, clock = _two_card_host()
    for peer in (a, b):
        _warm_answers(peer, _http_error(500))
    broker.plan_and_apply([])
    assert broker._in_flight == {}, "a definite failure must release its claim"
    assert broker._in_flight_devices() == {}
    clock["t"] += 30
    broker.plan_and_apply([])
    assert sum(p.calls.count(("warm", "llm_title")) for p in (a, b)) == 2, \
        "with nothing in flight the planner may place the unit again at once"


def test_a_gateway_timeout_is_not_a_definite_failure():
    # 504/502/408 are a proxy or relay saying it got NO answer from the node —
    # the load may still be running, so it stays in flight like a timeout.
    broker, a, b, clock = _two_card_host()
    for peer in (a, b):
        _warm_answers(peer, _http_error(504))
    broker.plan_and_apply([])
    assert broker._in_flight, "an unanswered warm is still treated as in flight"


def test_an_evict_that_raises_still_clears_its_in_flight():
    # 2026-11-01 11:51:48: hostd evicted a still-"loading" llm_general from a
    # hung node; the evict raised before the in-flight cleanup, so the phantom
    # placement held the card until the TTL. The raise itself still aborts the
    # plan (`test_failed_eviction_dispatch_does_not_increment_telemetry`).
    from livestack_node.planner import Evict, Plan
    import livestack_node.hostbroker as hb
    broker, a, b, clock = _two_card_host()
    broker.plan_and_apply([])
    loading = next(p for p in (a, b) if ("warm", "llm_title") in p.calls)
    key = next(iter(broker._in_flight))

    def hung(kind):
        raise TimeoutError("timed out")
    loading.evict = hung
    real_plan = hb.plan
    try:
        hb.plan = lambda world, policy: Plan((Evict(key[0], key[1], "test"),))
        with pytest.raises(TimeoutError):
            broker.plan_and_apply([])
    finally:
        hb.plan = real_plan
    assert broker._in_flight == {}


def test_one_unresponsive_peer_does_not_abandon_the_rest_of_the_plan():
    broker, a, b, clock = _two_card_host()
    def boom(kind, device=None, budget=None):
        a.calls.append(("warm", kind)); raise TimeoutError("read timed out")
    a.warm = boom
    broker.plan_and_apply([])          # must not raise


def test_a_peer_that_stops_answering_still_holds_what_it_held():
    # A node's facade blocks while it loads or serves a big model — exactly when
    # it holds the most. One missed probe used to erase its placements, so the
    # planner re-placed a unit that was sitting right there.
    broker, a, b, clock = _two_card_discovered_host()
    broker.plan_and_apply([])
    loading = next(p for p in (a, b) if ("warm", "llm_title") in p.calls)
    loading.arrive()                      # it finished loading and is serving
    clock["t"] += 30
    broker.plan_and_apply([])             # observed resident; in-flight cleared
    assert broker._in_flight == {}

    def busy(*_a, **_k):
        raise OSError("facade blocked serving a request")
    loading.units = busy
    loading.placements = busy

    for _ in range(3):
        clock["t"] += 30
        broker.plan_and_apply([])
    assert sum(p.calls.count(("warm", "llm_title")) for p in (a, b)) == 1, \
        "a busy node's resident model must not be duplicated onto the other card"


def test_a_resident_unit_that_blinks_out_is_not_immediately_replaced():
    # A node answers "resident?" with a 2s health probe against its own model
    # server, so a BUSY unit reports absent. One such sample used to be enough
    # to warm a second 21.7 GB copy onto the other card.
    broker, a, b, clock = _two_card_discovered_host()
    broker.plan_and_apply([])
    holder = next(p for p in (a, b) if ("warm", "llm_title") in p.calls)
    holder.arrive()
    clock["t"] += 30
    broker.plan_and_apply([])                    # observed resident

    holder._resident = False                     # busy: the probe timed out
    for _ in range(2):
        clock["t"] += 20
        broker.plan_and_apply([])
    assert sum(p.calls.count(("warm", "llm_title")) for p in (a, b)) == 1, \
        "a busy unit reporting absent must not be re-placed on the other card"


def test_a_unit_that_stays_gone_is_eventually_believed():
    # Stickiness is a debounce, not amnesia: a real disappearance past the grace
    # window is acted on.
    broker, a, b, clock = _two_card_discovered_host()
    broker.residency_grace_s = 60.0
    broker.plan_and_apply([])
    holder = next(p for p in (a, b) if ("warm", "llm_title") in p.calls)
    holder.arrive()
    clock["t"] += 30
    broker.plan_and_apply([])

    holder._resident = False
    clock["t"] += 200                            # well past the grace window
    broker.plan_and_apply([])
    assert sum(p.calls.count(("warm", "llm_title")) for p in (a, b)) == 2, \
        "a unit that is really gone should be placed again"


def test_a_unit_its_owner_says_is_gone_is_not_remembered_resident():
    # The process-node facade starts and stops its worker, so its "not resident"
    # is a fact, not a probe that timed out on a busy server. Remembering the unit
    # resident for the grace window made the broker GRANT without dispatching a warm
    # (2026-11-06 00:50-00:51Z: Mac polyasr reclaimed on idle, then two dictations
    # refused "grant did not warm this provider").
    broker, a, b, clock = _two_card_discovered_host()
    broker.residency_grace_s = 90.0
    broker.plan_and_apply([])
    holder = next(p for p in (a, b) if ("warm", "llm_title") in p.calls)
    holder.arrive()
    clock["t"] += 30
    broker.plan_and_apply([])

    holder._resident = False                     # the owner reclaimed it
    holder.authoritative_absent = lambda: frozenset({"llm_title"})
    clock["t"] += 20                             # well inside the 90 s grace
    broker.plan_and_apply([])
    assert sum(p.calls.count(("warm", "llm_title")) for p in (a, b)) == 2, \
        "an owner-confirmed absence must be acted on at once, not after the grace window"


def test_a_unit_reported_stopped_is_absent_whoever_owns_residence():
    # harmony-llm's `resident` is a health probe, so its absence is only a sample;
    # but a unit it reports `stopped` has no engine process at all. Remembering it
    # resident granted flash_next "resident" onto a card an image worker had since
    # filled (xc-tower-ubuntu 2026-12-02).
    from livestack_node.hostbroker import RestPeer
    peer = RestPeer("http://127.0.0.1:1")
    peer._snap = {"units": [
        {"kind": "flash_next", "resident": False, "stopped": True},
        {"kind": "inkling_mini", "resident": False},
        {"kind": "embed_multi", "resident": True, "stopped": False},
    ]}
    assert peer.authoritative_absent() == frozenset({"flash_next"})
    peer._snap["residence_authority"] = "owner"
    assert peer.authoritative_absent() == frozenset({"flash_next", "inkling_mini"})


def _image_routing_unit(kind, quantization="nf4", depth=False):
    attributes = {
        "class": "imagegen", "task": "text_to_image",
        "model": "Qwen/Qwen-Image-2512", "revision": "e" * 40,
        "quantization": quantization,
    }
    if depth:
        attributes.update(
            depth_guide=True, controlnet_model="test/Qwen-ControlNet",
            controlnet_revision="f" * 40,
            controlnet_config_sha256="0" * 64,
        )
    return Unit(kind, {"vram_bytes": 24 if depth else 20}, attributes=attributes)


def _image_candidates(units, requirements):
    from livestack_node.planner import WorldState, candidate_kinds
    return candidate_kinds(
        WorldState(units=units, devices=()),
        Request("image-route", "", requires=requirements),
    )


def test_mixed_text_and_depth_image_workers_keep_distinct_aggregates_and_routes():
    from livestack_node.hostbroker import aggregate_units
    text = _image_routing_unit("qwen_image_2512")
    depth = _image_routing_unit("qwen_image_2512_depth_nf4", depth=True)
    merged = aggregate_units({
        (text.kind, "text-peer"): text,
        (depth.kind, "depth-peer"): depth,
    })

    assert set(merged) == {text.kind, depth.kind}
    assert merged[text.kind].footprint == {"vram_bytes": 20}
    assert merged[depth.kind].footprint == {"vram_bytes": 24}
    assert "depth_guide" not in merged[text.kind].attributes
    assert merged[depth.kind].attributes == depth.attributes
    assert _image_candidates(merged, depth.attributes) == [depth.kind]


def _crossed_image_pair_has_no_guided_route(kind, advertised, requested):
    from livestack_node.hostbroker import aggregate_units
    text = _image_routing_unit("qwen_image_2512")
    crossed = _image_routing_unit(kind, advertised, depth=True)
    merged = aggregate_units({
        (text.kind, "text-peer"): text,
        (crossed.kind, "crossed-peer"): crossed,
    })
    requirements = dict(crossed.attributes, quantization=requested)

    assert merged[crossed.kind].attributes["quantization"] == advertised
    assert _image_candidates(merged, requirements) == []


def test_nf4_depth_kind_with_int8_attributes_cannot_satisfy_nf4_route():
    _crossed_image_pair_has_no_guided_route(
        "qwen_image_2512_depth_nf4", "int8", "nf4")


def test_int8_depth_kind_with_nf4_attributes_cannot_satisfy_int8_route():
    _crossed_image_pair_has_no_guided_route(
        "qwen_image_2512_depth_int8", "nf4", "int8")


# --- broker-owned exclusive-device leases -----------------------------------

class ExclusivePeer:
    def __init__(self, base, kind, *, resident=True, busy=False, loading=False,
                 residency=Residency.UNPINNED, loaded_at=0.0, free=24_000,
                 reclaim_free=None):
        self.base = base
        self.host_id = "node_d"
        self.device_id = "gpu0"
        self.unit = Unit(kind, {"vram_bytes": 4_000}, priority=20,
                         residency=residency, min_residency_s=15.0)
        self._resident = resident
        self._busy = busy
        self._loading = loading
        self._loaded_at = loaded_at
        self.free = free
        self.reclaim_free = reclaim_free
        self.calls = []

    def units(self):
        return {self.unit.kind: self.unit}

    def placements(self):
        if not self._resident:
            return []
        return [Placement(self.unit.kind, self.device_id,
                          loaded_at=self._loaded_at, busy=self._busy,
                          loading=self._loading)]

    def device_memory(self):
        return None if self.free is None else {"vram_bytes": self.free}

    def device_capacity(self):
        return {"vram_bytes": 24_000}

    def warm(self, kind, device=None, budget=None):
        self.calls.append(("warm", kind, device, budget))
        self._resident = True
        self._loading = False

    def evict(self, kind):
        self.calls.append(("evict", kind))
        self._resident = False
        self._busy = False
        self._loading = False

    def reclaim(self):
        self.calls.append(("reclaim",))
        if self.reclaim_free is not None:
            self.free = self.reclaim_free
        return {"freed_bytes": 0}


def _exclusive_broker(*peers, clock=None, store=None, dispatch=True):
    device = Device("gpu0", "node_d", capacity={"vram_bytes": 24_000},
                    reserved={"vram_bytes": 0})
    return HostBroker([device], list(peers), clock=clock or (lambda: 1000.0),
                      exclusive_store=store, dispatch=dispatch)


def _exclusive_request(request_id="exclusive-1", kind="alpha", owner="alice"):
    return Request(request_id, kind, owner=owner, created_at=1000.0)


def _calls(peer, name):
    return [call for call in peer.calls if call[0] == name]


def test_exclusive_drains_two_managed_peers_reclaims_and_is_idempotent():
    alpha = ExclusivePeer("http://alpha", "alpha", free=12_000,
                          reclaim_free=24_000)
    beta = ExclusivePeer("http://beta", "beta", free=12_000,
                         reclaim_free=24_000)
    broker = _exclusive_broker(alpha, beta)
    request = _exclusive_request()

    granted = broker.acquire_exclusive(request, "gpu0", 24_000,
                                       wait_timeout_s=5, ttl_s=60)
    assert granted == {
        "granted": True, "exclusive_device": True, "device_id": "gpu0",
        "lease_id": granted["lease_id"], "request_id": "exclusive-1",
        "state": "exclusive", "free_bytes": 24_000,
        "min_free_bytes": 24_000, "blockers": [], "reason": None,
    }
    assert granted["lease_id"].startswith("device-lease-")
    assert _calls(alpha, "evict") == [("evict", "alpha")]
    assert _calls(beta, "evict") == [("evict", "beta")]
    assert len(_calls(alpha, "reclaim")) == 1
    assert len(_calls(beta, "reclaim")) == 1

    repeated = broker.acquire_exclusive(request, "gpu0", 24_000,
                                        wait_timeout_s=5, ttl_s=60)
    assert repeated == granted
    assert len(_calls(alpha, "evict")) == 1
    assert len(_calls(beta, "evict")) == 1
    assert len(_calls(alpha, "reclaim")) == 1
    assert len(_calls(beta, "reclaim")) == 1


def test_exclusive_busy_tenant_is_not_evicted_and_release_allows_retry():
    peer = ExclusivePeer("http://alpha", "alpha", busy=True, free=20_000,
                         reclaim_free=24_000)
    broker = _exclusive_broker(peer, clock=time.monotonic)

    blocked = broker.acquire_exclusive(
        _exclusive_request("busy-request"), "gpu0", 24_000,
        wait_timeout_s=0.01)
    assert blocked["granted"] is False
    assert blocked["state"] == "timeout"
    assert blocked["lease_id"] is None
    assert blocked["blockers"] == [{"type": "busy", "kind": "alpha"}]
    assert peer.calls == []

    peer._busy = False
    granted = broker.acquire_exclusive(
        _exclusive_request("after-release"), "gpu0", 24_000,
        wait_timeout_s=1)
    assert granted["granted"] is True
    assert _calls(peer, "evict") == [("evict", "alpha")]
    assert len(_calls(peer, "reclaim")) == 1


def test_exclusive_busy_tenant_waits_within_the_callers_window():
    """node-a 2026-11-03: inpainting with harmony_wait_s 3600 was
    refused after the 240 s drain bound because asr was busy. A tenant that is
    finishing its work holds the drain up to the caller's window; only a stuck
    drain is bounded by wait_timeout_s."""
    peer = ExclusivePeer("http://alpha", "alpha", busy=True, free=20_000,
                         reclaim_free=24_000)
    broker = _exclusive_broker(peer, clock=time.monotonic)
    finish = _threading.Timer(0.4, lambda: setattr(peer, "_busy", False))
    finish.start()
    started = time.monotonic()
    granted = broker.acquire_exclusive(
        _exclusive_request("busy-then-idle"), "gpu0", 24_000,
        wait_timeout_s=0.1, queue_wait_s=5)
    finish.join()
    assert granted["granted"] is True, granted
    assert time.monotonic() - started >= 0.4
    assert peer.calls[0] == ("evict", "alpha")

    # The window still bounds it: busy past the caller's window times out.
    peer = ExclusivePeer("http://alpha", "alpha", busy=True)
    broker = _exclusive_broker(peer, clock=time.monotonic)
    started = time.monotonic()
    refused = broker.acquire_exclusive(
        _exclusive_request("busy-past-window"), "gpu0", 24_000,
        wait_timeout_s=0.05, queue_wait_s=0.3)
    assert refused["state"] == "timeout"
    assert 0.25 <= time.monotonic() - started < 1.5
    assert peer.calls == []

    # A stuck drain (memory unknown) is not extended by the caller's window.
    peer = ExclusivePeer("http://alpha", "alpha", resident=False, free=None)
    broker = _exclusive_broker(peer, clock=time.monotonic)
    started = time.monotonic()
    stuck = broker.acquire_exclusive(
        _exclusive_request("stuck"), "gpu0", 24_000,
        wait_timeout_s=0.1, queue_wait_s=30)
    assert stuck["state"] == "timeout"
    assert stuck["blockers"] == [{"type": "memory_unknown"}]
    assert time.monotonic() - started < 1.5


def test_exclusive_external_memory_and_unknown_memory_fail_closed():
    for free, expected in (
            (23_999, {"type": "external_memory", "free_bytes": 23_999,
                      "min_free_bytes": 24_000}),
            (None, {"type": "memory_unknown"})):
        peer = ExclusivePeer("http://alpha", "alpha", resident=False, free=free)
        broker = _exclusive_broker(peer, clock=time.monotonic)
        result = broker.acquire_exclusive(
            _exclusive_request(f"memory-{free}"), "gpu0", 24_000,
            wait_timeout_s=0.01)
        assert result["granted"] is False
        assert result["state"] == "timeout"
        assert result["lease_id"] is None
        assert result["blockers"] == [expected]
        assert peer.calls == []


def test_exclusive_busy_floor_and_in_flight_blockers_do_not_evict():
    for blocker in ("busy", "residency_floor", "in_flight"):
        peer = ExclusivePeer(
            "http://alpha", "alpha", busy=blocker == "busy",
            loading=blocker == "in_flight",
            loaded_at=time.monotonic() if blocker == "residency_floor" else 0.0)
        broker = _exclusive_broker(peer, clock=time.monotonic)
        result = broker.acquire_exclusive(
            _exclusive_request(blocker), "gpu0", 24_000,
            wait_timeout_s=0.01)
        assert result["granted"] is False, blocker
        assert result["state"] == "timeout", blocker
        assert result["blockers"] == [{"type": blocker, "kind": "alpha"}], blocker
        assert peer.calls == [], blocker


def test_exclusive_hard_pin_is_terminal_and_names_the_blocker():
    peer = ExclusivePeer("http://alpha", "alpha", residency=Residency.HARD_PIN)
    broker = _exclusive_broker(peer)
    result = broker.acquire_exclusive(
        _exclusive_request("hard-pin"), "gpu0", 24_000, wait_timeout_s=5)
    assert result["granted"] is False
    assert result["state"] == "failed"
    assert result["reason"] == "hard_pin"
    assert result["blockers"] == [{"type": "hard_pin", "kind": "alpha"}]
    assert result["lease_id"] is None
    assert peer.calls == []


def test_exclusive_owner_only_readmission_and_release_restore_sharing():
    peer = ExclusivePeer("http://alpha", "alpha", resident=False)
    broker = _exclusive_broker(peer)
    granted = broker.acquire_exclusive(
        _exclusive_request(), "gpu0", 24_000, wait_timeout_s=5, ttl_s=60)
    lease_id = granted["lease_id"]

    assert broker.valid_exclusive_owner(lease_id, "alice", "gpu0") is True
    assert broker.valid_exclusive_owner(lease_id, "bob", "gpu0") is False
    assert broker.valid_exclusive_owner(lease_id, "alice", "gpu1") is False
    assert broker.valid_exclusive_owner("device-lease-missing", "alice", "gpu0") is False

    for bypass in (None, "device-lease-missing"):
        plan_result = broker.plan_and_apply(
            [_exclusive_request(f"ordinary-{bypass}", owner="bob")],
            device_lease_id=bypass)
        assert plan_result.of(Grant) == []
        assert plan_result.of(Load) == []
        assert len(plan_result.of(Defer)) == 1
    assert peer.calls == []

    owner_plan = broker.plan_and_apply(
        [_exclusive_request("owner-work")], device_lease_id=lease_id)
    assert [(g.request_id, g.device_id) for g in owner_plan.of(Grant)] == [
        ("owner-work", "gpu0")]
    assert len(_calls(peer, "warm")) == 1

    assert broker.exclusive_release(lease_id) is True
    assert broker.valid_exclusive_owner(lease_id, "alice", "gpu0") is False
    shared = broker.plan_and_apply([_exclusive_request("shared-after", owner="bob")])
    assert [g.request_id for g in shared.of(Grant)] == ["shared-after"]


def test_exclusive_second_owner_cannot_acquire_an_active_lease():
    peer = ExclusivePeer("http://alpha", "alpha", resident=False)
    broker = _exclusive_broker(peer)
    first = broker.acquire_exclusive(
        _exclusive_request("first", owner="alice"), "gpu0", 24_000,
        wait_timeout_s=5)

    second = broker.acquire_exclusive(
        _exclusive_request("second", owner="bob"), "gpu0", 24_000,
        wait_timeout_s=5)
    assert second["granted"] is False
    assert second["lease_id"] is None
    assert second["blockers"] == [{"type": "other_owner", "owner": "alice"}]
    assert broker.valid_exclusive_owner(first["lease_id"], "alice", "gpu0") is True


def test_exclusive_heartbeat_extends_ttl_and_expiry_revokes_owner_access():
    now = [1000.0]
    peer = ExclusivePeer("http://alpha", "alpha", resident=False)
    broker = _exclusive_broker(peer, clock=lambda: now[0])
    granted = broker.acquire_exclusive(
        _exclusive_request(), "gpu0", 24_000, wait_timeout_s=5, ttl_s=10)
    lease_id = granted["lease_id"]

    now[0] = 1009.0
    assert broker.exclusive_heartbeat(lease_id, ttl_s=20) is True
    assert broker.exclusive_store.get_lease(lease_id)["expires_at"] == 1029.0
    now[0] = 1028.0
    assert broker.valid_exclusive_owner(lease_id, "alice", "gpu0") is True
    now[0] = 1029.0
    assert broker.valid_exclusive_owner(lease_id, "alice", "gpu0") is False
    assert broker.exclusive_heartbeat(lease_id, ttl_s=20) is False
    expired_world = broker.snapshot(device_lease_id=lease_id)
    assert expired_world.device_leases["gpu0"]["state"] == "exclusive"
    expired_plan = broker.plan_and_apply(
        [_exclusive_request("expired-owner")], device_lease_id=lease_id)
    assert expired_plan.of(Grant) == [] and expired_plan.of(Load) == []
    assert broker.exclusive_heartbeat("device-lease-missing") is False
    assert broker.exclusive_release("device-lease-missing") is False


def test_exclusive_expiry_fences_until_managed_placements_are_gone():
    now = [1000.0]
    peer = ExclusivePeer("http://alpha", "alpha", resident=False)
    broker = _exclusive_broker(peer, clock=lambda: now[0])
    granted = broker.acquire_exclusive(
        _exclusive_request(), "gpu0", 24_000, wait_timeout_s=5, ttl_s=30)
    lease_id = granted["lease_id"]

    peer._resident = True
    peer._busy = True
    now[0] = 1031.0
    broker.reconcile_exclusive()
    expired = broker.exclusive_store.get_lease(lease_id)
    assert expired["state"] == "expired_draining"
    assert expired["blockers"] == [{"type": "busy", "kind": "alpha"}]
    assert broker.exclusive_heartbeat(lease_id) is False
    fenced = broker.plan_and_apply([_exclusive_request("other", owner="bob")])
    assert fenced.of(Grant) == [] and fenced.of(Load) == []

    peer._resident = False
    peer._busy = False
    broker.reconcile_exclusive()
    assert broker.exclusive_store.get_lease(lease_id)["state"] == "released"
    assert broker.exclusive_store.active("gpu0") == []
    shared = broker.plan_and_apply([_exclusive_request("shared", owner="bob")])
    assert [g.request_id for g in shared.of(Grant)] == ["shared"]


def test_exclusive_active_lease_survives_store_reopen(tmp_path):
    from livestack_node.device_leases import DeviceLeaseStore

    path = str(tmp_path / "exclusive.sqlite3")
    first_store = DeviceLeaseStore(path)
    first_peer = ExclusivePeer("http://alpha", "alpha", resident=False)
    first_broker = _exclusive_broker(first_peer, store=first_store)
    granted = first_broker.acquire_exclusive(
        _exclusive_request(), "gpu0", 24_000, wait_timeout_s=5, ttl_s=60)
    lease_id = granted["lease_id"]
    first_store.close()

    reopened = DeviceLeaseStore(path)
    try:
        second_peer = ExclusivePeer("http://alpha-new", "alpha", resident=False)
        broker = _exclusive_broker(second_peer, store=reopened)
        world = broker.snapshot()
        assert world.device_leases["gpu0"]["state"] == "exclusive"
        assert world.device_leases["gpu0"]["lease_id"] == lease_id
        assert broker.valid_exclusive_owner(lease_id, "alice", "gpu0") is True
        assert broker.exclusive_heartbeat(lease_id, ttl_s=90) is True
        assert broker.exclusive_store.get_lease(lease_id)["expires_at"] == 1090.0

        ordinary = broker.plan_and_apply([_exclusive_request("other", owner="bob")])
        assert ordinary.of(Grant) == [] and ordinary.of(Load) == []
        owner = broker.plan_and_apply(
            [_exclusive_request("owner-after-restart")], device_lease_id=lease_id)
        assert [g.request_id for g in owner.of(Grant)] == ["owner-after-restart"]
        assert broker.exclusive_release(lease_id) is True
        assert broker.snapshot().device_leases == {}
    finally:
        reopened.close()


# --- Queued exclusive acquisition (2026-11-02): a request that can wait queues
# behind another request's lease instead of being refused with other_owner. ---

import threading as _threading


def _acquire_async(broker, request_id, owner="bob", **kwargs):
    out = {}

    def run():
        out["result"] = broker.acquire_exclusive(
            _exclusive_request(request_id, owner=owner), "gpu0", 24_000,
            wait_timeout_s=5, **kwargs)

    thread = _threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, out


def _wait_queued(broker, request_ids, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with broker._exclusive_condition:
            if broker._exclusive_waiters.get("gpu0", []) == list(request_ids):
                return
        time.sleep(0.01)
    raise AssertionError(f"waiters {broker._exclusive_waiters} != {request_ids}")


def test_exclusive_waiter_is_granted_after_the_holder_releases():
    peer = ExclusivePeer("http://alpha", "alpha", resident=False)
    broker = _exclusive_broker(peer, clock=time.monotonic)
    first = broker.acquire_exclusive(
        _exclusive_request("first", owner="alice"), "gpu0", 24_000,
        wait_timeout_s=5, ttl_s=60)
    assert first["granted"] is True

    thread, out = _acquire_async(broker, "second", queue_wait_s=10)
    _wait_queued(broker, ["second"])
    time.sleep(0.2)
    assert "result" not in out
    assert broker.exclusive_release(first["lease_id"]) is True
    thread.join(5)
    assert out["result"]["granted"] is True
    assert out["result"]["request_id"] == "second"
    assert broker._exclusive_waiters == {}


def test_exclusive_wait_budget_expiry_is_an_explicit_refusal():
    peer = ExclusivePeer("http://alpha", "alpha", resident=False)
    broker = _exclusive_broker(peer, clock=time.monotonic)
    first = broker.acquire_exclusive(
        _exclusive_request("first", owner="alice"), "gpu0", 24_000,
        wait_timeout_s=5, ttl_s=60)

    started = time.monotonic()
    refused = broker.acquire_exclusive(
        _exclusive_request("second", owner="bob"), "gpu0", 24_000,
        wait_timeout_s=5, queue_wait_s=0.3)
    assert time.monotonic() - started >= 0.3
    assert refused["granted"] is False
    assert refused["lease_id"] is None
    assert refused["state"] == "other_owner"
    assert refused["request_id"] == "second"
    assert refused["blockers"] == [{"type": "other_owner", "owner": "alice"}]
    assert "waited" in refused["reason"] and "first" in refused["reason"]
    assert broker._exclusive_waiters == {}
    assert broker.valid_exclusive_owner(first["lease_id"], "alice", "gpu0") is True


def test_exclusive_waiters_are_served_in_arrival_order():
    peer = ExclusivePeer("http://alpha", "alpha", resident=False)
    broker = _exclusive_broker(peer, clock=time.monotonic)
    first = broker.acquire_exclusive(
        _exclusive_request("first", owner="alice"), "gpu0", 24_000,
        wait_timeout_s=5, ttl_s=60)

    second_thread, second = _acquire_async(broker, "second", queue_wait_s=10)
    _wait_queued(broker, ["second"])
    third_thread, third = _acquire_async(broker, "third", owner="carol", queue_wait_s=10)
    _wait_queued(broker, ["second", "third"])

    broker.exclusive_release(first["lease_id"])
    second_thread.join(5)
    assert second["result"]["granted"] is True
    time.sleep(0.2)
    assert "result" not in third        # still behind the second's lease
    _wait_queued(broker, ["third"])

    broker.exclusive_release(second["result"]["lease_id"])
    third_thread.join(5)
    assert third["result"]["granted"] is True
    assert third["result"]["request_id"] == "third"


def test_exclusive_waiter_proceeds_when_a_dead_holder_lapses_at_ttl():
    peer = ExclusivePeer("http://alpha", "alpha", resident=False)
    broker = _exclusive_broker(peer, clock=time.monotonic)
    dead = broker.acquire_exclusive(
        _exclusive_request("dead", owner="alice"), "gpu0", 24_000,
        wait_timeout_s=5, ttl_s=0.5)
    assert dead["granted"] is True

    # Nobody heartbeats the dead holder's lease and no reconcile loop runs:
    # the waiter itself must notice the lapse.
    started = time.monotonic()
    granted = broker.acquire_exclusive(
        _exclusive_request("waiter", owner="bob"), "gpu0", 24_000,
        wait_timeout_s=5, queue_wait_s=10)
    assert granted["granted"] is True
    assert 0.4 <= time.monotonic() - started < 5
    assert broker.exclusive_store.get_lease(dead["lease_id"])["state"] == "released"


def test_exclusive_beyond_device_capacity_is_refused_without_waiting():
    peer = ExclusivePeer("http://alpha", "alpha", resident=False)
    broker = _exclusive_broker(peer, clock=time.monotonic)
    started = time.monotonic()
    refused = broker.acquire_exclusive(
        _exclusive_request("too-big"), "gpu0", 24_001,
        wait_timeout_s=5, queue_wait_s=10)
    assert time.monotonic() - started < 1
    assert refused["granted"] is False
    assert refused["reason"] == "exceeds_capacity"
    assert broker.exclusive_store.active("gpu0") == []


def test_exclusive_drain_leaves_a_just_granted_unit_for_the_grant_hold():
    # node-a 2026-11-02 14:45:28: drama3 was warmed for a waiting TTS
    # admission and drained by the next FLUX exclusive acquisition 1 s later,
    # before the caller's facade could start the request it was granted for.
    peer = ExclusivePeer("http://alpha", "alpha", resident=False, free=20_000,
                         reclaim_free=24_000)
    # The grant hold alone: a unit whose residency floor is 0 (a reported load
    # now carries its real load time, so a 15 s floor would hold it too).
    peer.unit = replace(peer.unit, min_residency_s=0.0)
    broker = _exclusive_broker(peer, clock=time.monotonic)
    broker.grant_hold_s = 0.4
    p = broker.plan_and_apply([Request("tts-1", "alpha", owner="voice",
                                       created_at=time.monotonic())])
    assert [g.device_id for g in p.of(Grant)] == ["gpu0"]

    started = time.monotonic()
    result = broker.acquire_exclusive(_exclusive_request("flux-2", owner="bob"),
                                      "gpu0", 24_000, wait_timeout_s=5)
    assert result["granted"] is True
    assert time.monotonic() - started >= 0.35
    assert _calls(peer, "evict") == [("evict", "alpha")]


# --- lease drain evicts only what the lease needs ----------------------------

class _SizedPeer(ExclusivePeer):
    """Tenants of one card share its free-bytes reading (`card`), as on hardware."""

    def __init__(self, base, kind, vram, card, *, keep_warm_s=0.0, **kw):
        super().__init__(base, kind, **kw)
        self.unit = Unit(kind, {"vram_bytes": vram}, priority=20,
                         residency=Residency.UNPINNED, min_residency_s=15.0,
                         keep_warm_s=keep_warm_s)
        self.card = card
        self.vram = vram

    def device_memory(self):
        return {"vram_bytes": self.card["free"]}

    def evict(self, kind):
        super().evict(kind)
        self.card["free"] += self.vram


def _drain(peers, tmp_path, min_free=20_000):
    from livestack_node.ledger import JsonlLedger
    ledger = JsonlLedger(str(tmp_path / "ledger.jsonl"))
    device = Device("gpu0", "node_d", capacity={"vram_bytes": 24_000},
                    reserved={"vram_bytes": 0})
    broker = HostBroker([device], list(peers), clock=lambda: 1000.0, ledger=ledger)
    result = broker.acquire_exclusive(_exclusive_request(), "gpu0", min_free,
                                      wait_timeout_s=5, ttl_s=60)
    return result, (tmp_path / "ledger.jsonl").read_text() if (tmp_path / "ledger.jsonl").exists() else ""


def test_lease_drain_evicts_nothing_when_free_already_meets_the_minimum(tmp_path):
    asr = _SizedPeer("http://asr", "asr", 8_000, {"free": 25_000})
    result, _ = _drain([asr], tmp_path)
    assert result["granted"] is True
    assert _calls(asr, "evict") == []


def test_lease_drain_evicts_only_the_tenant_that_covers_the_deficit(tmp_path):
    card = {"free": 15_000}
    small = _SizedPeer("http://s", "small", 2_000, card)
    big = _SizedPeer("http://b", "big", 6_000, card)
    result, _ = _drain([small, big], tmp_path)
    assert result["granted"] is True
    assert _calls(big, "evict") == [("evict", "big")]
    assert _calls(small, "evict") == []


def test_lease_drain_spares_a_keep_warm_tenant_when_another_suffices(tmp_path):
    card = {"free": 15_000}
    warm = _SizedPeer("http://w", "warm", 6_000, card, keep_warm_s=600.0, loaded_at=900.0)
    cold = _SizedPeer("http://c", "cold", 6_000, card)
    result, _ = _drain([warm, cold], tmp_path)
    assert result["granted"] is True
    assert _calls(cold, "evict") == [("evict", "cold")]
    assert _calls(warm, "evict") == []


def test_lease_drain_still_evicts_a_keep_warm_tenant_when_it_is_the_only_way(tmp_path):
    warm = _SizedPeer("http://w", "warm", 6_000, {"free": 15_000}, keep_warm_s=600.0, loaded_at=900.0)
    result, _ = _drain([warm], tmp_path)
    assert result["granted"] is True
    assert _calls(warm, "evict") == [("evict", "warm")]


def test_lease_drain_evict_is_written_to_the_decision_ledger(tmp_path):
    import json
    victim = _SizedPeer("http://v", "victim", 6_000, {"free": 15_000})
    result, text = _drain([victim], tmp_path)
    rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    row = next(r for r in rows if r.get("decision") == "evict" and r.get("kind") == "victim")
    assert row["reason"].startswith("lease-drain: lease ")
    out = row["outcome"]
    assert (out["device_id"], out["needed_bytes"], out["free_bytes"], out["footprint_bytes"]) == (
        "gpu0", 20_000, 15_000, 6_000)
    assert out["lease_id"] == result["lease_id"]


def test_active_oversize_arrival_on_one_card_does_not_block_a_grant_on_another(tmp_path):
    # Reproduce a 409 at the busy peer. HostBroker dispatches pressure
    # evictions first, so an unrelated worker cannot warm if it reaches it.
    first = Device("joe/0", "joe", capacity={"vram_bytes": 8e9})
    second = Device("joe/1", "joe", capacity={"vram_bytes": 8e9}, reserved={"vram_bytes": 0.3e9})
    llm = FakePeer("joe", first.id, Unit("trial", {"vram_bytes": 5e9}, priority=5000,
                                        selector={"device_id": first.id}))
    earlier = FakePeer("joe", second.id, Unit("embed", {"vram_bytes": 1e9}), resident=True)
    voice = FakePeer("joe", second.id, Unit("voice", {"vram_bytes": 5e9}, min_residency_s=0),
                     resident=True, busy=True)
    voice.placements = lambda: [Placement("voice", second.id, loaded_at=890, served=True, busy=voice._busy)]
    voice.device_memory = lambda: {"vram_bytes": 0.1e9}
    ledger = JsonlLedger(str(tmp_path / "history.jsonl"))
    broker = HostBroker([first, second], [earlier, voice, llm], clock=lambda: 1000.0, ledger=ledger)
    def reject_if_busy(kind):
        if voice._busy:
            raise RuntimeError("HTTP 409: busy")
        FakePeer.evict(voice, kind)
    voice.evict = reject_if_busy
    actions = broker.plan_and_apply([Request("r", "trial", created_at=1000)])
    assert [g.device_id for g in actions.of(Grant)] == [first.id]
    assert llm.calls == [("warm", "trial")]
    assert voice.calls == earlier.calls == []
    decisions = [r["decision"] for r in ledger.read()]
    assert "grant" in decisions and "evict" not in decisions
    voice._busy = False
    broker.plan_and_apply([])
    assert voice.calls == [("evict", "voice")]
    assert not earlier.calls
    assert any(row["decision"] == "evict" and "footprint_exceeded" in str(row) for row in ledger.read())
