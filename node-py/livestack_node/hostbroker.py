"""hostbroker.py — host-level planning broker.

The planner is a pure function; this is the thin authority that runs it across the
model-server **processes** sharing one host's devices and dispatches the resulting
evict/load actions to the owning process. It is what makes preemption work on a
single host where polyasr, polytts and chipgen are *separate processes* on one GPU
(an in-process Coordinator can only move its own units).

A ``Peer`` is one model server, reached via its ``/livestack`` facade (or any
object satisfying the duck type): it reports the units it can host and what it has
resident/busy, and obeys ``warm``/``evict``. The broker keeps NO durable state —
peers are ground truth and are re-snapshotted on every decision (soft state), so a
broker restart rebuilds from the fleet.

This is the single-host degenerate case of the mesh domain planner; the same
``HostBroker.plan_and_apply`` runs on a federated WorldState once peers span hosts.
"""
from __future__ import annotations

import math
import os
import threading
import time
import urllib.parse
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from dataclasses import replace
from typing import Callable, Dict, List, Mapping, Optional, Tuple

from .planner import (
    DEFAULT_DEVICE_RESERVE_BYTES, Device, Placement, Request, Unit, WorldState, PlannerPolicy, plan, Residency,
    Load, Evict, Grant, Defer, Yield, Plan, MEASURED_SOURCES,
)
from .membership import MIA, MembershipPolicy, PeerRoster, RosterFull, probe_interval
from .fleet_probes import FailedProbe, observations, observe_capabilities, observed_capability
from .reservations import ReservationLedger
from .ledger import Candidate, Decision, JsonlLedger
from .device_leases import DeviceLeaseStore, current_boot_id
from .gpu_identity import NO_GPU
from .host_health import HostHealthFile
from .faults import FaultBook


class _UnitTelemetry:
    """Bounded, process-local workload counters and caller latency samples."""

    BUCKET_S = 60
    BUCKETS = 60
    MAX_KINDS = 64
    MAX_SAMPLES = 256
    MAX_COUNT = (1 << 53) - 1
    MAX_WALL_S = 365 * 24 * 60 * 60
    COUNTERS = ("admitted", "completed", "failed", "evicted")

    def __init__(self, clock):
        self._clock = clock
        self._lock = threading.Lock()
        self._by_kind = {}
        self._truncated = False

    def _state_locked(self, kind, now, *, create):
        if (not isinstance(kind, str) or not kind or len(kind) > 128 or
                len(kind.encode("utf-8", errors="replace")) > 128):
            self._truncated = True
            return None
        state = self._by_kind.get(kind)
        if state is not None or not create:
            return state
        if len(self._by_kind) >= self.MAX_KINDS:
            self._truncated = True
            return None
        state = {
            "observed_from_s": int(now // self.BUCKET_S) * self.BUCKET_S,
            "buckets": {name: {} for name in self.COUNTERS},
            "saturated": set(),
            "latencies_ms": deque(maxlen=self.MAX_SAMPLES),
        }
        self._by_kind[kind] = state
        return state

    def ensure(self, kind, *, now=None):
        now = float(self._clock() if now is None else now)
        if not math.isfinite(now):
            return
        with self._lock:
            self._state_locked(kind, now, create=True)

    def increment(self, kind, counter, *, now=None):
        if counter not in self.COUNTERS:
            return
        now = float(self._clock() if now is None else now)
        if not math.isfinite(now):
            return
        bucket = int(now // self.BUCKET_S) * self.BUCKET_S
        oldest = bucket - (self.BUCKETS - 1) * self.BUCKET_S
        with self._lock:
            state = self._state_locked(kind, now, create=True)
            if state is None:
                return
            counts = state["buckets"][counter]
            value = counts.get(bucket, 0)
            if value < self.MAX_COUNT:
                value += 1
            counts[bucket] = value
            if value == self.MAX_COUNT:
                state["saturated"].add((counter, bucket))
            for name in self.COUNTERS:
                old = state["buckets"][name]
                for start in tuple(old):
                    if start < oldest:
                        del old[start]
                        state["saturated"].discard((name, start))

    def record_latency(self, kind, wall_s, *, now=None):
        if isinstance(wall_s, bool) or not isinstance(wall_s, (int, float)):
            return False
        wall_s = float(wall_s)
        if (not math.isfinite(wall_s) or wall_s < 0 or
                wall_s > self.MAX_WALL_S):
            return False
        latency_ms = wall_s * 1000.0
        if not math.isfinite(latency_ms):
            return False
        now = float(self._clock() if now is None else now)
        if not math.isfinite(now):
            return False
        with self._lock:
            state = self._state_locked(kind, now, create=True)
            if state is None:
                return False
            state["latencies_ms"].append(latency_ms)
        return True

    @staticmethod
    def _percentile(values, fraction):
        ordered = sorted(values)
        rank = max(1, math.ceil(fraction * len(ordered)))
        return round(ordered[rank - 1], 1)

    def snapshot(self, *, queue_depths=None, queue_depth_complete=True, now=None):
        now = float(self._clock() if now is None else now)
        if not math.isfinite(now):
            now = float(self._clock())
        queue_depths = queue_depths or {}
        for kind in queue_depths:
            self.ensure(kind, now=now)
        current = int(now // self.BUCKET_S) * self.BUCKET_S
        oldest = current - (self.BUCKETS - 1) * self.BUCKET_S
        with self._lock:
            by_kind = {}
            for kind, state in self._by_kind.items():
                for name in self.COUNTERS:
                    buckets = state["buckets"][name]
                    for start in tuple(buckets):
                        if start < oldest:
                            del buckets[start]
                            state["saturated"].discard((name, start))
                row = {"observed_from_s": state["observed_from_s"]}
                for counter in self.COUNTERS:
                    buckets = state["buckets"][counter]
                    row[counter] = [
                        {"start_s": start, "count": buckets[start],
                         **({"saturated": True}
                            if (counter, start) in state["saturated"] else {})}
                        for start in sorted(buckets)
                        if oldest <= start <= current
                    ]
                samples = list(state["latencies_ms"])
                row["latency_sample_count"] = len(samples)
                if samples:
                    row["p50_ms"] = self._percentile(samples, 0.50)
                    row["p95_ms"] = self._percentile(samples, 0.95)
                depth = queue_depths.get(kind)
                if (queue_depth_complete and isinstance(depth, int) and
                        not isinstance(depth, bool) and 0 <= depth <= self.MAX_COUNT):
                    row["queue_depth"] = depth
                by_kind[kind] = row
            return {
                "bucket_s": self.BUCKET_S,
                "window_s": self.BUCKET_S * self.BUCKETS,
                "queue_depth_complete": bool(queue_depth_complete),
                "truncated_unit_kinds": self._truncated,
                "by_kind": by_kind,
            }


def _res_max(a: Mapping[str, float], b: Mapping[str, float]) -> Dict[str, float]:
    return {k: max(float(a.get(k, 0.0)), float(b.get(k, 0.0)))
            for k in set(a) | set(b)}


def aggregate_units(per_peer: Mapping[Tuple[str, str], Unit],
                    peer_devices: Optional[Mapping[str, str]] = None,
                    peer_candidates: Optional[Mapping[str, Tuple[str, ...]]] = None,
                    ) -> Dict[str, Unit]:
    """Fold `(kind, peer) -> Unit` reports down to the per-kind map the planner
    consumes.

    The broker used to do this with `units.setdefault(kind, unit)` — first peer
    wins, every later report silently dropped. That is wrong whenever two nodes
    on one host serve the same kind, which is the normal shape here: two polyasr
    processes on node-a, one per card. The planner's `Unit` is per-kind
    by design (one resident copy serves unlimited leases), and two engines of a
    kind are two *placements* of it — which `placements` already models. So the
    fix is not to give the planner a second unit; it is to stop losing the
    reports and to fold them conservatively:

    * footprint and activation headroom take the elementwise MAX. Under-reserving
      is the OOM direction, and "whichever peer we happened to probe first" is
      not a defensible way to choose.
    * priority takes the MIN (lower = more important) and residency the most
      pinned tier, for the same reason: the stronger claim wins.
    * `min_resident` takes the MAX — a fleet-wide warm floor is a floor.
    * `footprint_source` is kept when every peer agrees, else it names the mix
      ("allocator+declared"). It used to be dropped, so a MEASURED footprint was
      planned and ledgered as "declared" (node-f 2026-10-02, two klein nodes, one
      measured) and a "vllm-startup" pair lost its reserve waiver. A mix is in no
      `MEASURED_SOURCES`, so the device reserve still covers the unmeasured peer.
      `measured_on` names the devices whose peer DID measure it, so that card is
      not charged the reserve on top of its measured figure. xc-tower-ubuntu
      2026-12-05: flash_next, measured at startup by the card-0 node and only
      declared by the card-1 node, folded to "declared+strata-startup"; the 2 GB
      reserve came back on card 0 and a 0.53 GB OCR load preempted it.
    * `admission_footprint` takes the MAX of each peer's admission need (its
      own, else its footprint); it used to be dropped, i.e. reset to "same as
      footprint".
    """
    # Which devices actually have a node serving each kind. A device is not a
    # server: several nodes share one card and serve different things, so
    # "24 GB free" is not the same as "this can run here". Empty (no peer
    # devices supplied) leaves `servable_on` empty, which constrains nothing.
    peer_devices = peer_devices or {}
    peer_candidates = peer_candidates or {}
    serves: Dict[str, set] = {}
    measured_on: Dict[str, set] = {}
    for (kind, peer), _u in per_peer.items():
        did = peer_devices.get(peer)
        if did:
            serves.setdefault(kind, set()).add(did)
            if _u.footprint_source in MEASURED_SOURCES:
                measured_on.setdefault(kind, set()).add(did)
        # A node that starts its worker on whichever cards the plan names
        # serves a split unit on every card it can see.
        if _u.max_devices > 1:
            serves.setdefault(kind, set()).update(peer_candidates.get(peer, ()))

    out: Dict[str, Unit] = {}
    for (kind, _peer), unit in sorted(per_peer.items()):
        prev = out.get(kind)
        if prev is None:
            out[kind] = replace(unit, servable_on=frozenset(serves.get(kind, ())),
                                measured_on=frozenset(measured_on.get(kind, ())))
            continue
        out[kind] = Unit(
            kind=kind,
            footprint=_res_max(prev.footprint, unit.footprint),
            priority=min(prev.priority, unit.priority),
            residency=Residency(min(int(prev.residency), int(unit.residency))),
            min_resident=max(prev.min_resident, unit.min_resident),
            reload_cost=max(prev.reload_cost, unit.reload_cost),
            selector=prev.selector or unit.selector,
            min_residency_s=max(prev.min_residency_s, unit.min_residency_s),
            serve_grace_s=max(prev.serve_grace_s, unit.serve_grace_s),
            restore_debounce_s=max(prev.restore_debounce_s, unit.restore_debounce_s),
            activation_headroom=_res_max(prev.activation_headroom,
                                         unit.activation_headroom),
            spread_group=prev.spread_group or unit.spread_group,
            attributes=dict(prev.attributes or unit.attributes),
            servable_on=frozenset(serves.get(kind, ())),
            measured_on=frozenset(measured_on.get(kind, ())),
            footprint_source="+".join(sorted(
                set(prev.footprint_source.split("+")) | {unit.footprint_source})),
            admission_footprint=(
                _res_max(prev.admission_footprint or prev.footprint,
                         unit.admission_footprint or unit.footprint)
                if prev.admission_footprint or unit.admission_footprint else {}),
            # A whole-device claim is contagious across peers of one kind (the
            # stronger claim wins, like every other conservative fold here).
            # The engine identity is carried for the LEDGER record only — the
            # planner never interprets it; first non-empty wins, and a peer
            # that says nothing does not erase what another peer said.
            exclusive_device=prev.exclusive_device or unit.exclusive_device,
            engine=prev.engine or unit.engine,
            engine_rev=prev.engine_rev or unit.engine_rev,
            keep_warm_s=max(prev.keep_warm_s, unit.keep_warm_s),
            max_devices=max(prev.max_devices, unit.max_devices),
            per_device_min=_res_max(prev.per_device_min, unit.per_device_min),
        )
    return out


def peer_key(peer) -> str:
    """Stable identity for a peer. A REST peer is identified by its facade URL,
    which is also what makes registration idempotent across node restarts; a
    fake in a test has no URL and falls back to object identity. Same rule
    sweep_leaks already used, lifted so membership and reclaim agree."""
    return getattr(peer, "base", None) or f"peer-{id(peer)}"


_EPS_TIME = 1e-9

# Exclusive-drain blockers that clear on their own: a tenant finishing its
# work, loading, just granted to a waiting caller, or under its residency
# floor. A drain held only by these waits within the caller's window.
# After a hold, how long the turn of a caller that was sent away is kept for it. `gpu_run` of an
# older release asks the fleet again every 30 s.
PLACE_KEPT_S = 45.0
SELF_CLEARING_BLOCKERS = frozenset({"busy", "in_flight", "granted", "residency_floor", "shared_job"})


class Peer:
    """Duck type for one model-server process. A real impl wraps the peer's
    ``/livestack`` REST facade; tests pass a fake."""
    host_id: str
    device_id: str

    def units(self) -> Mapping[str, Unit]: ...          # pragma: no cover
    def placements(self) -> List[Placement]: ...        # pragma: no cover
    def device_memory(self) -> Optional[Mapping[str, float]]: ...  # pragma: no cover
    def device_capacity(self) -> Optional[Mapping[str, float]]: ...  # pragma: no cover
    def warm(self, kind: str) -> None: ...              # pragma: no cover
    def evict(self, kind: str) -> None: ...             # pragma: no cover

    def reclaim(self) -> None:
        """Hand back cached device memory. A peer with no process of its own has none."""


class LocalDeviceMeterPeer(Peer):
    """A broker-local meter for a device with no model-server facade: a CUDA index, or the
    card's uuid (read through nvidia-smi) when the host's cards changed under the indexes."""
    def __init__(self, host_id: str, device_id: str, logical_device):
        by_uuid = isinstance(logical_device, str)
        if not by_uuid and (type(logical_device) is not int or logical_device < 0):
            raise ValueError("logical_device must be a nonnegative CUDA index")
        from .meters import cuda_meter, nvidia_smi_meter
        self.base = f"local-meter://{device_id}"
        self.host_id = host_id
        self.device_id = device_id
        self._meter = (nvidia_smi_meter(logical_device, device_id) if by_uuid
                       else cuda_meter(logical_device))
        self.quiet: Callable[[str], bool] = lambda _device: False   # out of service: do not open it
        self._reading: Optional[threading.Thread] = None

    def units(self):
        return {}

    def placements(self):
        return []

    def _read(self, key):
        """On a side thread: a driver that hangs must not hold the plan that asked."""
        if self.quiet(self.device_id) or (self._reading is not None and self._reading.is_alive()):
            return None
        got: list = []
        self._reading = threading.Thread(target=lambda: got.append(self._meter()), daemon=True)
        self._reading.start()
        self._reading.join(5.0)
        return got[0].get(key) if got and got[0] else None

    def device_memory(self):
        return self._read("free")

    def device_capacity(self):
        return self._read("capacity")

    def warm(self, kind: str) -> None:
        raise RuntimeError("a device meter cannot warm a unit")

    def evict(self, kind: str) -> None:
        raise RuntimeError("a device meter cannot evict a unit")


class HostBroker:
    def __init__(self, devices=None, peers: Optional[List[Peer]] = None,
                 policy: Optional[PlannerPolicy] = None,
                 clock: Optional[Callable[[], float]] = None,
                 log: Callable[[str], None] = lambda *_: None,
                 device_config: Optional[dict] = None,
                 default_capacity: Optional[dict] = None,
                 membership: Optional[MembershipPolicy] = None,
                 extra_units: Optional[Mapping[str, Unit]] = None,
                 dispatch: bool = True,
                 ledger: Optional[JsonlLedger] = None,
                 snapshot_store=None,
                 emitter: str = "host-broker",
                 emitter_id: str = "host-broker",
                 in_flight_ttl_s: float = 900.0,
                 residency_grace_s: float = 90.0,
                 mesh_suspect_probe_s: Optional[float] = None,
                 exclusive_store=None,
                 grant_hold_s: float = 30.0):
        # devices: a FIXED list (single-host / tests). If None, devices are
        # DISCOVERED from the peers' reported device_ids (federated / multi-host),
        # each sized from device_config[device_id] or default_capacity. That is the
        # whole of "federation": the same plan() runs over one device or many.
        # (kind, device_id) -> when we dispatched a load that has not yet shown
        # up as resident. THE BROKER IS THE ONLY PLACE THIS IS KNOWABLE: a node
        # loading a 21.7 GB model reports `resident: false` for the minutes it
        # takes, so without this the next planning cycle sees no copy and places
        # a second one on the other card. Cleared when the peer reports the unit
        # resident, when we evict it, or after `in_flight_ttl_s` — the last of
        # which is a safety net, not the mechanism: a load that dies silently
        # must not reserve a card forever.
        self.snapshot_store = snapshot_store
        self._in_flight: Dict[Tuple[str, str], Tuple[float, str]] = {}
        # One plan at a time, from its snapshot to the record of what it decided
        # (`plan_and_apply`). Each admission plans on its own thread; without it
        # two plans 0.23 s apart read the same world and both gave GPU1 away:
        # xc-tower-ubuntu 2026-12-02 08:01:47, flash_next (exclusive) and a FLUX
        # depth split whose primary was that same card. The dispatch itself stays
        # outside: a warm can take minutes, and a node it reaches may admit back.
        self._plan_lock = threading.Lock()
        # Direct observations and planning share each peer's residence cache.
        self._fleet_read_lock = threading.Lock()
        self._fleet_inventory_observed = False
        self._view_refresh_lock = threading.Lock()
        # (kind, device) of loads this broker is still committing or sending: their
        # node has not been asked yet, so its "not loading" is not news (`settled`).
        self._dispatching: set = set()
        # peer key -> its last successful units/placements read (see
        # `_remembered_peer`): a peer that stops answering must not read as a
        # peer that stopped holding.
        self._last_good: Dict[str, dict] = {}
        # peer key -> the node id that peer last reported. Remembered across
        # cycles so two addresses for one process stay one node even when one
        # of them fails a probe; see `snapshot`.
        self._node_id_seen: Dict[str, str] = {}
        # (kind, device_id) -> when we last saw it reported resident. A node
        # decides residency with a 2-SECOND health probe against its own model
        # server, so a unit that is merely BUSY reports absent; believing one
        # such sample is enough to re-place a model that never went anywhere.
        # (peer key, kind, device) -> when that PEER last reported it resident.
        # Keyed by peer, not by (kind, device) alone: see
        # `_with_recently_resident`, where a shared key made every node that
        # merely DECLARES a unit re-assert another node's copy of it.
        self._resident_at: Dict[Tuple[str, str, str], float] = {}
        # Per (peer, kind, device): when the broker first saw it resident, whether
        # it has served since, when it was last busy, and the node's served
        # counter then. Stamped onto placements so the planner's residency floor
        # counts from the real load (`_stamp_lifecycle`; planner `_protected`).
        self._life: Dict[Tuple[str, str, str], dict] = {}
        self._life_t0: Optional[float] = None
        # peer key -> its device id, so `aggregate_units` can say which devices
        # can actually serve each kind.
        self._peer_device: Dict[str, str] = {}
        # peer key -> every device the node can start its worker on (a split
        # unit's candidates); a node that does not say is its one device.
        self._peer_candidates: Dict[str, Tuple[str, ...]] = {}
        # (kind, device) -> (span, share) of an in-flight or remembered card of
        # a SPLIT copy, so it is charged its share and not the whole unit.
        self._span_of: Dict[Tuple[str, str], Tuple[Tuple[str, ...], Dict[str, float]]] = {}
        # (device, host that lost the claim) already reported, so each
        # contradiction is logged once and not every planning cycle.
        self._host_conflicts: set = set()
        self.residency_grace_s = float(residency_grace_s)
        self.in_flight_ttl_s = float(in_flight_ttl_s)
        # Phase 8 (meshlink backbone): re-probe cadence for a peer demoted to
        # suspect by a NAMED transport degradation (tunnel down / relay quota)
        # — the event-driven rung membership's age-based suspect sits above.
        # Short, because the whole point is catching a relay restart within
        # seconds; bounded, because the override never applies at mia.
        self.mesh_suspect_probe_s = float(
            mesh_suspect_probe_s if mesh_suspect_probe_s is not None
            else os.environ.get("LIVESTACK_MESH_SUSPECT_PROBE_S", 10.0))
        self.devices = list(devices) if devices is not None else None
        self.peers: List[Peer] = list(peers or [])
        self.policy = policy or PlannerPolicy()
        self._clock = clock
        self._log = log
        # The reservation ledger (`reservations.py`): grants reserve, evictions
        # release only when the memory comes back, a load commits before it starts.
        self.reservations = ReservationLedger(log=log)
        # The unit catalog (`unit_catalog.py`), set by hostd on a dispatching host broker.
        self.catalog = None
        self.device_config = device_config or {}
        # Hosted-backend health, keyed by device id. Set by whatever probes the
        # endpoint (hostd's reconcile loop); an unhealthy backend simply stops
        # being a candidate, so demand falls back to the GPU with no other
        # special case in the planner.
        self.hosted_available: Dict[str, bool] = {}
        self.device_holds: Dict[str, str] = {}
        # This HOST's durable health gate (host_health.py): while held, every
        # local device is held — never a placement, eviction or warm target —
        # whatever RAM or VRAM it measures. A file, so a restart, a reboot or a
        # capacity change cannot lift it; read per plan, so no restart applies it.
        self.host_health = HostHealthFile()
        # Which NVIDIA cards this machine has (gpu_identity.LocalGpus), set by hostd on a
        # dispatching host broker: an id naming a card that is not here is never planned on.
        self.local_gpus = None
        # What is broken (`faults.py`), and what the other brokers published about theirs.
        self.faults = FaultBook()
        self.fault_watch = None
        self.outcomes = None
        self.reach: Dict[str, dict] = {}            # host -> {how, at, boot_id, error}: this broker's own links
        self.peer_faults: Dict[str, dict] = {}      # host -> {faults, reach, outcomes, cards}
        self.fault_rev = 0                          # grows with every change known here; `gpu_run` waits on it
        self._card_sizes: Dict[str, dict] = {}      # device -> capacity when it was last seen
        self.fault_moves = self._world_moves = 0    # of this broker's own record, and those the last plan saw
        self.fault_changed = threading.Event()      # a change of our own, to be told to the others
        self.fault_hints: set = set()               # brokers that said they have changed
        self.fault_hinted = threading.Event()
        self.replan = threading.Event()             # plan now and not at the next tick
        # Kinds no peer will ever report (e.g. "build" on a peerless BUILD-host
        # broker). Without them, admit() for such a kind defers "unknown kind".
        self.extra_units: Dict[str, Unit] = dict(extra_units or {})
        # The broker's own lease ledger for hosted backends. Peers are ground
        # truth for what they host, but a hosted device HAS no peer — nobody
        # else can say how busy it is, so the broker must, or the planner's
        # concurrency check always sees an empty house. A lease that stops
        # heartbeating expires: a dead leaseholder must not hold capacity.
        self.hosted_leases: Dict[str, dict] = {}
        self.hosted_lease_ttl_s = float(os.environ.get("LIVESTACK_LEASE_TTL_S", "120"))
        # The fleet broker's PolicyRuntime (set by hostd), which appends each
        # policy-granted lease's outcome to the policy record stream when the
        # lease ends. None on a host broker: nothing is recorded.
        self.policy_runtime = None
        self._lease_lock = threading.Lock()     # the reconcile thread snapshots too
        self.exclusive_store = exclusive_store or DeviceLeaseStore(":memory:")
        self._exclusive_condition = threading.Condition()
        # Arrival order of exclusive acquisitions queued behind another
        # request's lease, per device (guarded by _exclusive_condition).
        self._exclusive_waiters: Dict[str, List[str]] = {}
        # ONE arrival order per device across kinds. Exclusive waiters and
        # plain admissions held by hostd (`wait_s`) used to queue in separate
        # lines, so a FLUX job that arrived after a waiting TTS request took
        # the device every time a lease ended (node-a, 2026-11-02/03;
        # see YAKGRID.md "One arrival order per device"). Both lines now record
        # when each waiter arrived, and each yields to an older waiter of the
        # other line that can be served on the same device.
        # exclusive request id -> arrival (guarded by _exclusive_condition).
        self._exclusive_arrived: Dict[str, float] = {}
        # Starting work on a card (`begin`, a share, an admission) and deciding that no more may
        # start (`restarts.Keeper.gate`) are done under this one lock.
        self.entry = threading.RLock()
        self.gate: Callable[[], Optional[dict]] = lambda: None     # asked with `entry` held, before work starts
        self.hold: Optional[dict] = None    # what callers are told while no new work starts; `set_hold`
        self._opened = float("-inf")        # when the last hold ended (or this broker started after one)
        # Callers sent away to ask again, by request id: {owner, devices, kind, arrived, seen}
        # (guarded by _exclusive_condition). `arrived` keeps their turn.
        self._places: Dict[str, dict] = {}
        # held plain admission id -> {"arrived", "kind", "requires",
        # "deferred_at"}: the start of its latest attempt that was not granted.
        self._admission_waiters: Dict[str, dict] = {}
        # (kind, device) -> when a requested admission was granted it. An
        # exclusive drain leaves that unit alone for `grant_hold_s`, so the
        # caller can start the work it waited for before the unit is evicted
        # (it is protected by being busy from then on).
        self._granted_at: Dict[Tuple[str, str], float] = {}
        self.grant_hold_s = float(grant_hold_s)
        # draining exclusive request id -> the caller's own deadline (its
        # queue_wait_s from arrival). While every blocker is a tenant finishing
        # work, the drain waits up to this rather than `wait_timeout_s`.
        self._exclusive_windows: Dict[str, float] = {}
        # Counters are exposed with epoch-second bucket starts; planner and
        # lease timestamps remain on the broker's monotonic clock.
        self._telemetry = _UnitTelemetry(time.time)
        self._lease_seq = 0
        # Leak reclaim bookkeeping: peer -> last attempt, and how often to retry.
        self._last_reclaim: Dict[str, float] = {}
        self.reclaim_interval_s = float(os.environ.get("LIVESTACK_RECLAIM_INTERVAL", "120"))
        # A lever that returns nothing must not be pulled on a fixed clock. Some
        # leaked memory CANNOT be returned by the node it is asked of (bytes
        # stuck in a segment a live block pins), and against that the 120 s
        # retry is an infinite loop with a log line in it: 265 identical
        # `freed=0.0GB` lines in 14 h, measured 2026-09-08 — the same shape as
        # the 92,089-line membership log this codebase already fixed once.
        # Back off per peer while nothing comes back, and reset the moment the
        # picture changes (more leaked, or some returned).
        self._reclaim_backoff: Dict[str, float] = {}
        self._reclaim_last_leak: Dict[str, int] = {}
        self.reclaim_backoff_max_s = float(
            os.environ.get("LIVESTACK_RECLAIM_BACKOFF_MAX", "3600"))
        self.default_capacity = default_capacity or {"vram_bytes": 24_000_000_000,
                                                     "reserved": DEFAULT_DEVICE_RESERVE_BYTES}
        # Membership: who is on this host, and who has gone. Peers passed to the
        # constructor are SEEDS (an operator said they ought to exist); peers
        # that arrive via register_url() announced themselves and are pruneable.
        # See membership.py and _plans/peer-membership.md.
        # dispatch=False is OBSERVE-ONLY: plan, report, dispatch nothing. It is
        # the whole safety property of a fleet broker — one card, one master.
        # Only the host broker on a machine may warm or evict units on that
        # machine; a second broker with a fleet-wide view would otherwise fight
        # every host broker it can see. Observe-only is proven by ABSENCE (no
        # warm/evict lines over a window), which is why the flag gates dispatch
        # rather than the planning that precedes it: the plan is the product.
        self.dispatch = dispatch
        self.ledger = ledger
        # The shared HOST-RAM ledger (host_ledger.HostLedger) of THIS machine,
        # set by the host broker that dispatches on it (never by a fleet
        # broker): task attempts' claims come in, `ram_bytes` loads go out.
        self.host_ledger = None
        self.emitter = emitter
        self.emitter_id = emitter_id
        # Per peer, an EWMA (0.7 old / 0.3 new) of the wall-clock cost of one
        # snapshot probe. This is the first and cheapest RTT in the system:
        # already paid for by a probe that has to happen anyway, and measured
        # from where the broker sits — which is also its limitation, and what
        # Phase 2's links matrix exists to remove.
        self.probe_ms: Dict[str, float] = {}
        # Phase 2: the links MATRIX. probe_ms above is distance from where this
        # broker sits — a star, and a client in Nanjing must not be ranked by
        # Vaughan's view of Nanjing. Each host broker measures its own distance
        # to the other hosts and publishes it; the fleet broker collects them all.
        # `link_ms` is this broker's own row; `peer_links` is everyone else's.
        # An unmeasured pair has NO OPINION rather than a default.
        self._link_peers: List[str] = []
        self._fleet_file_seen: Tuple[float, List[str]] = (-1.0, [])
        self.link_ms: Dict[str, float] = {}
        self.peer_links: Dict[str, Dict[str, float]] = {}
        self.host_id: Optional[str] = None
        self._capabilities: Dict[str, dict] = {}
        self._capability_at: Dict[str, float] = {}
        self._capability_observed_at_ms: Dict[str, int] = {}
        self.capability_ttl_s = float(os.environ.get("LIVESTACK_CAPABILITY_TTL", "15"))
        self.roster = PeerRoster(membership, clock=clock or time.monotonic, log=log,
                                 on_transition=self._emit_transition,
                                 on_evict=self._forget_peer)
        self._last_probe_error: Dict[str, str] = {}
        # peer key -> the STABLE degradation name (mesh_tunnel_down,
        # relay_quota) of the last probe failure that carried one. Only
        # MeshPeer's dial raises exceptions with a `degradation` attribute —
        # urllib-era RestPeer failures never do — so this map is empty for an
        # all-HTTP roster and the http membership path is untouched. The name
        # (not the message text) is what membership rows, transition records
        # and evict citations key on.
        self._probe_degradation: Dict[str, str] = {}
        # (kind, peer) -> Unit, as of the last snapshot. The planner gets the
        # folded per-kind map; this keeps WHO reported what, which the fleet view
        # needs and the folded map cannot express.
        self.peer_units: Dict[Tuple[str, str], Unit] = {}
        # peer -> what that peer reported about itself last snapshot (which units
        # are resident and busy, its process/host memory), stamped with when.
        self.peer_report: Dict[str, dict] = {}
        # peer -> the peer it turned out to be the same process as.
        self.peer_alias: Dict[str, str] = {}
        for p in self.peers:
            self.roster.seed(peer_key(p))

    def _probe_order(self, peer):
        """Registered peers before seeded ones. The node's own announced address
        is a fact; a seed is an operator's guess at the same thing, and when the
        two turn out to be one process the fact should be the row that survives."""
        key = peer_key(peer)
        rec = self.roster._records.get(key)
        return (0 if rec is not None and rec.source != "seed" else 1, key)

    def _claim_host(self, discovered, device_id, host_id, peer_key, primary):
        """File a card under the host a node says it is on.

        A card belongs to one machine, and the planner trusts the host it is
        filed under: it pools host RAM by it and never splits a unit across two
        hosts. Nodes do not always agree. Many name their host after the
        SERVICE ("xc-tower-ubuntu-polytts25"), a habit from when device ids
        were "<host>/gpu0", while their device id is the card's own,
        "<machine>/<uuid hash>". Filed by whichever node answered last, the
        same card moved between hosts from cycle to cycle, and a unit too big
        for one card could never be split across two (FLUX.2 on xc-tower,
        2026-11-29). So a disagreement is settled by the device id: once any
        node names the machine the id names, the card stays filed there, and
        each disagreement is logged once. Otherwise a node's own card is filed under its host (the last
        report wins, as before) and a card it only could use does not
        displace one another node already filed."""
        prev = discovered.get(device_id)
        if prev is None or prev == host_id:
            discovered[device_id] = host_id
            return
        machine = device_id.split("/", 1)[0] if "/" in device_id else None
        if prev != machine and (host_id == machine or primary):
            discovered[device_id] = host_id
        lost = host_id if discovered[device_id] == prev else prev
        if (device_id, lost) not in self._host_conflicts:
            self._host_conflicts.add((device_id, lost))
            self._log(f"[hostbroker] device {device_id} is claimed by two hosts, {prev!r} and "
                      f"{host_id!r} (from {peer_key}); filed under {discovered[device_id]!r}")

    def _resolve_devices(self, discovered: dict,
                         measured_caps: Optional[Mapping[str, Mapping[str, float]]] = None) -> list:
        host_held = self.host_health.read()["held"]
        if self.devices is not None:
            # Hosted backends are not this host's memory; a held host keeps them.
            return [d for d in self.devices if d.hosted] if host_held else self.devices
        measured_caps = measured_caps or {}
        out = []
        for did, hid in sorted(discovered.items()):
            # A held device is the operator's, not the planner's: it is never a
            # placement, eviction or warm target. Dropped from the world, so
            # nothing else has to know it exists (placements a peer still reports
            # on it are already ignored for an unknown device).
            if host_held or self.device_holds.get(did) or self.device_config.get(did, {}).get("hold"):
                continue
            # No card behind it: a GPU node on a host without one, or a card that was removed,
            # replaced, or sits behind a driver that cannot be read.
            if did.endswith("/" + NO_GPU) or (self.local_gpus and self.local_gpus.refuses(did)):
                continue
            # A card that is out of service, or whose host is, is no more in the world
            # than a held one: nothing is placed there and its residents are no copies.
            if self.device_out(did, loads=False) or self._stand_in(did):
                continue
            # Capacity precedence: explicit device_config (operator intent) > MEASURED
            # (the device's real total / recommended working set) > default guess. So a
            # node that reports its true size auto-sizes its budget instead of being
            # clamped by the conservative LIVESTACK_VRAM_GB default.
            if did in self.device_config:
                cap = self.device_config[did]
                vram = cap["vram_bytes"]
                reserved = cap.get("reserved", 0)
            elif did in measured_caps and measured_caps[did].get("vram_bytes"):
                vram = measured_caps[did]["vram_bytes"]
                reserved = self.default_capacity.get("reserved", 0)
            else:
                cap = self.default_capacity
                vram = cap["vram_bytes"]
                reserved = cap.get("reserved", 0)
            out.append(Device(did, hid, capacity={"vram_bytes": vram},
                              reserved={"vram_bytes": reserved}))
        out.extend(self._hosted_devices())
        return out

    # -- faults (faults.py) --------------------------------------------------
    def part_out(self, part: str) -> Optional[str]:
        """Why ``part`` takes no new work: this broker's record, else what its own host published."""
        why = self.faults.out(part)
        host = part.split(":", 1)[-1].split("/", 1)[0]
        if why is None and host != self.host_id:
            row = ((self.peer_faults.get(host) or {}).get("faults") or {}).get(part)
            why = row.get("out") if isinstance(row, dict) and isinstance(row.get("out"), str) else None
            heard = (self.reach.get(host) or {})
            if why and heard.get("how") != "ok":
                why += "; its host has not answered since it said so"
        return why

    def fault_moved(self, _part: str) -> None:
        """`FaultBook.changed`: called with the book locked, so it only sets flags."""
        self.fault_rev += 1
        self.fault_moves += 1
        self.fault_changed.set()
        self.replan.set()

    def tell_faults(self) -> None:
        """Wake what waits here, and tell every other broker to read this one again. They are only
        told to look: what they then believe is what this broker answers. One that is missed, or
        too old to know the call, reads it at its next round."""
        with self._exclusive_condition:
            self._exclusive_condition.notify_all()
        self.roster.probe_soon()

        def one(entry):
            base = entry.split("=", 1)[-1].rstrip("/")
            try:
                _http(f"{base}/yakgrid/faults/changed", {"host": self.host_id}, timeout=3)
            except Exception:
                pass
        entries = [e for e in self.link_peers if (self.reach.get(e.split("=", 1)[0]) or {}).get("how") in (None, "ok")]
        if entries:
            with ThreadPoolExecutor(max_workers=min(16, len(entries))) as pool:
                list(pool.map(one, entries))

    def device_out(self, device_id: str, loads: bool = True) -> Optional[str]:
        """The same for a card, which is also out while its host is. ``loads=False``: may what is resident
        there still answer? (Yes when only disk, memory or a replaced driver stop new loads.)"""
        host = f"host:{self._host_of(device_id)}"
        why = None if not loads and self.faults.loads_only(f"device:{device_id}") else self.part_out(f"device:{device_id}")
        if why is None and (loads or not self.faults.loads_only(host)):
            why = self.part_out(host)
        return why

    def _host_of(self, device_id: str) -> str:
        """A card's id begins with its machine's name; this broker may go by another (`LIVESTACK_HOST_ID`)."""
        return self.host_id if self.host_id and device_id in self.faults.cards else device_id.rsplit("/", 1)[0]

    def _stand_in(self, device_id: str) -> bool:
        """A node that starts beside a dead card cannot read its id and calls it `<host>/gpu0`
        (`facade.resolve_device_id`): the fenced card again, under a name with no fence."""
        host, _, name = device_id.rpartition("/")
        return (name == "gpu0" and device_id not in self.faults.cards and device_id not in self.device_config
                and any(d.rsplit("/", 1)[0] == host and self.faults.out(f"device:{d}") for d in self.faults.cards))

    def _without_faulty_services(self, units: Dict[str, Unit], placements) -> Dict[str, Unit]:
        """Take each unit off the cards where it may not be started: its service there is fenced, or
        the host takes no new loads and the unit is not resident."""
        resident = {(p.kind, p.device_id) for p in placements if not p.loading}
        out = {}
        for kind, unit in units.items():
            kept = frozenset(
                d for d in unit.servable_on
                if not self.faults.out(f"service:{d}/{kind}")
                and ((kind, d) in resident or not (self.faults.loads_only(f"device:{d}")
                                                   or self.faults.loads_only(f"host:{self._host_of(d)}"))))
            # Empty means "anywhere" to the planner, so nowhere needs a name of its own.
            out[kind] = unit if kept == unit.servable_on else replace(unit, servable_on=kept or frozenset({"(out of service)"}))
        return out

    def claimed_hosts(self) -> Dict[str, str]:
        """Hosts a person took out. Said for them, because one on an older release cannot say it."""
        return {part.split(":", 1)[1]: why for part, rec in list(self.faults.parts.items())
                if part.startswith("host:") and rec["person"] for why in [self.faults.out(part)] if why}

    def service_out(self, kind: str, requires: Mapping) -> Optional[str]:
        """Why no card can serve this request: every one that has a node for it is out. None while one can."""
        from .planner import _unit_satisfies
        reasons = []
        for (unit_kind, key), unit in list(self.peer_units.items()):
            if not (unit_kind == kind if kind else (requires and _unit_satisfies(unit, requires))):
                continue
            for device in self._peer_candidates.get(key) or (self._peer_device.get(key),):
                why = device and (self.device_out(device, loads=False) or self.part_out(f"service:{device}/{unit_kind}"))
                if not why:
                    return None
                reasons.append(f"{device}: {why}")
        return "; ".join(sorted(set(reasons))) or None

    def work_done(self, part: str, since: float) -> List[dict]:
        """What ran on a card from ``since`` (wall time) on: its exclusive jobs and the models that
        answered or were loaded there. For their owners to recheck; nothing here acts on it."""
        device = part.split(":", 1)[1]
        rows = [{"what": "job", "owner": l["owner"], "request_id": l["request_id"], "from": l["began"], "to": l["ended"],
                 "state": l["state"]} for l in self.exclusive_store.history(device, since, self._now(), time.time())]
        served: Dict[tuple, dict] = {}
        for rec in (self.ledger.read(since=since, limit=100000) if self.ledger is not None else []):
            if device not in str(rec.get("chosen") or ""):
                continue
            key = (rec.get("kind"), rec.get("decision"), (rec.get("request") or {}).get("owner"))
            row = served.setdefault(key, {"what": rec.get("decision"), "model": rec.get("kind"), "owner": key[2],
                                          "from": rec["ts"], "to": rec["ts"], "times": 0})
            row["to"], row["times"] = rec["ts"], row["times"] + 1
        return sorted(rows + list(served.values()), key=lambda r: r["to"] or r["from"], reverse=True)

    def _hosted_devices(self) -> list:
        """Hosted backends declared by the operator, appended to the discovered
        local devices.

        A hosted backend is not discovered — nothing on this host reports it —
        so it can only ever come from configuration. Entries are the
        ``device_config`` rows carrying ``hosted: true``; they are ignored by the
        local-device loop above because no peer discovers their id.
        """
        out = []
        for did, cfg in sorted(self.device_config.items()):
            if not cfg.get("hosted"):
                continue
            capacity = {}
            if cfg.get("concurrency"):
                capacity["concurrency"] = float(cfg["concurrency"])
            out.append(Device(
                did, cfg.get("host_id", "hosted"),
                capacity=capacity,
                labels=cfg.get("labels", {}),
                hosted=True,
                cost_bias=float(cfg.get("cost_bias", 0.0)),
                available=self.hosted_available.get(did, True),
            ))
        return out

    # -- host pool -----------------------------------------------------------
    #
    # Host RAM is shared by every device on the machine and is planned the same
    # way VRAM is (yakgrid-engine-units design §3): measured free, one reserve
    # off the top, claims subtracted until the measurement reflects them.
    HOST_RAM_RESERVE_BYTES = 1 << 30

    LOAD_HELD_MAX_AGE_S = 15.0

    def _host_pools(self, units: Mapping[str, Unit], placements: List[Placement],
                    device_hosts: Mapping[str, str]):
        """(hosts, host_reserve): host_id -> free RAM (and the reserve already
        subtracted from it), from the freshest peer `host_mem` reading.

        Every peer on a host measures the SAME machine (`meters.host_mem`, i.e.
        MemAvailable), so the freshest reading wins. The reserve is taken off
        the top (default 1 GiB, the hostview/host-memory-ledger default — below
        it is "none free", not "1 GiB to spend"), and the claims of LOADING
        units are subtracted: a load still arriving is not yet visible in
        MemAvailable (the `host-memory-ledger` §3 term, applied once).

        A host nobody measures is simply ABSENT — unmeasured is not empty, and
        the planner refuses a `ram_bytes` unit there by name rather than
        placing it into whatever RAM happens to exist.
        """
        reserve = float(self.default_capacity.get(
            "host_ram_reserve_bytes", self.HOST_RAM_RESERVE_BYTES))
        freshest: Dict[str, Tuple[float, float]] = {}
        for key, rep in self.peer_report.items():
            avail = (rep.get("host_mem") or {}).get("available_bytes")
            if not isinstance(avail, (int, float)):
                continue
            # A facade's host label may name a GPU/service, while the
            # resolved device belongs to the physical host's shared RAM pool.
            hid = device_hosts.get(self._peer_device.get(key)) or self._remembered_host(key)
            if not hid:
                continue
            at = float(rep.get("at") or 0.0)
            if hid not in freshest or at > freshest[hid][0]:
                freshest[hid] = (at, float(avail))
        if self.dispatch and self.host_id and self.host_id not in freshest:
            # No node here reports the host's RAM (an older yakgrid-llm does not), but
            # this broker runs ON the host: read it here rather than call it
            # unmeasured and refuse every `ram_bytes` unit (zz-whitby 2026-12-02,
            # inkling_mini "host memory unmeasured" on a broker upgrade).
            try:
                from .meters import host_mem
                mine = (host_mem() or {}).get("available_bytes")
                if isinstance(mine, (int, float)):
                    freshest[self.host_id] = (time.time(), float(mine))
            except Exception:
                pass
        # What each load holds so far, as its node measures it. A reading much older than
        # the host's own is not subtracted: that load may be gone and its RAM given back.
        taken: Dict[Tuple[str, str], float] = {}
        for key, rep in self.peer_report.items():
            hid = device_hosts.get(self._peer_device.get(key)) or self._remembered_host(key)
            if hid not in freshest or freshest[hid][0] - float(rep.get("at") or 0.0) > self.LOAD_HELD_MAX_AGE_S:
                continue
            for kind, held in (rep.get("loading_host_bytes") or {}).items():
                if isinstance(held, (int, float)):
                    # One copy per kind and host: with two, the smaller is the safe one.
                    prev = taken.get((hid, kind))
                    taken[(hid, kind)] = float(held) if prev is None else min(prev, float(held))
        loading: Dict[str, float] = {}
        for pl in placements:
            if not pl.loading:
                continue
            # A split unit has one row per card and one claim on the host's RAM: its
            # primary row's (planner `_holds_host_share`).
            if pl.span and pl.device_id != pl.span[0]:
                continue
            hid = device_hosts.get(pl.device_id)
            if hid is None:
                continue
            claim = max(0.0, float((units.get(pl.kind).footprint
                                    if units.get(pl.kind) else {}).get("ram_bytes", 0.0)))
            # Only the part it has not taken yet: MemAvailable already shows the rest.
            claim = max(0.0, claim - taken.get((hid, pl.kind), 0.0))
            loading[hid] = loading.get(hid, 0.0) + claim
        # THE OTHER PLANNER'S CLAIMS (host_ledger): a task attempt admitted to
        # this machine may grow to its cap, and MemAvailable shows only what it
        # has touched so far. Without this, an attempt promised 10 GiB holding 2
        # left 8 GiB that looked free, and a 45 GiB load could be granted into it.
        promised = self._ledger_attempts_outstanding()
        self._last_units = units          # what note_waiting sizes a refused load by
        hosts: Dict[str, Dict[str, float]] = {}
        host_reserve: Dict[str, Dict[str, float]] = {}
        for hid, (_at, avail) in freshest.items():
            held = float(promised) if hid == self.host_id else 0.0
            hosts[hid] = {"ram_bytes": max(0.0, avail - reserve - loading.get(hid, 0.0) - held)}
            host_reserve[hid] = {"ram_bytes": reserve}
        self._ledger_sync_loads(units, placements, device_hosts)
        return hosts, host_reserve

    def _ledger_attempts_outstanding(self) -> int:
        if self.host_ledger is None:
            return 0
        try:
            from .hostview import attempt_memory
            return self.host_ledger.attempt_outstanding_bytes(attempt_memory())
        except Exception:                 # planning input, never a planning failure
            return 0

    # A load entry outlives the last cycle that saw it by this long; the host
    # broker replans every few seconds, so a dead broker's entries lapse fast.
    LEDGER_LOAD_TTL_S = 30.0

    def _ledger_sync_loads(self, units: Mapping[str, Unit], placements: List[Placement],
                           device_hosts: Mapping[str, str]) -> None:
        """Publish this machine's `ram_bytes` units that are LOADING, and clear
        the entry of one that became resident. A WAITING entry (`note_waiting`)
        is left to lapse on its own: the request that needs the unit refreshes
        it for as long as it keeps asking."""
        if self.host_ledger is None or not self.host_id:
            return
        try:
            ram = {k: float(u.footprint.get("ram_bytes", 0) or 0) for k, u in units.items()
                   if isinstance(u.footprint, Mapping) and u.footprint.get("ram_bytes")}
            here = [p for p in placements if p.kind in ram
                    and device_hosts.get(p.device_id) == self.host_id]
            for p in here:
                if p.loading:
                    self.host_ledger.put("load", p.kind, ttl_s=self.LEDGER_LOAD_TTL_S,
                                         ram_bytes=int(ram[p.kind]), state="loading",
                                         reason=f"loading on {p.device_id}")
                else:
                    self.host_ledger.drop("load", p.kind)
        except Exception:
            pass

    def note_waiting(self, kinds, reason: str) -> None:
        """A `ram_bytes` load was refused for host memory: say so on the
        ledger, so task placement stops admitting attempts here (the drain).
        The refused request refreshes this by asking again."""
        if self.host_ledger is None:
            return
        units = getattr(self, "_last_units", {}) or {}
        for kind in kinds:
            u = units.get(kind)
            ram = float((u.footprint or {}).get("ram_bytes", 0)) if u is not None and isinstance(
                u.footprint, Mapping) else 0.0
            if ram > 0:
                self.host_ledger.put("load", kind, ttl_s=self.LEDGER_LOAD_TTL_S,
                                     ram_bytes=int(ram), state="waiting", reason=reason[:200])

    # -- hosted lease ledger (the broker IS the source of truth here) ---------
    def _now(self, now: Optional[float] = None) -> float:
        return now if now is not None else (self._clock() if self._clock else time.time())

    def record_admitted(self, kind: str, now: Optional[float] = None) -> None:
        """Record a caller grant made by the fleet-scheduler admission path."""
        self._telemetry.increment(kind, "admitted", now=now)

    def _record_request_grants(self, plan_result, requested_ids):
        for grant in plan_result.of(Grant):
            if grant.request_id in requested_ids:
                self._telemetry.increment(grant.kind, "admitted")

    def status_counters(self, *, queue_depths=None,
                        queue_depth_complete: bool = True,
                        now: Optional[float] = None) -> dict:
        """Bounded read-only counters plus queue gauges from the current peer view."""
        return self._telemetry.snapshot(
            queue_depths=queue_depths,
            queue_depth_complete=queue_depth_complete,
            now=now,
        )

    def hosted_checkout(self, device_id: str, kind: str, owner: str,
                        now: Optional[float] = None,
                        decision_id: Optional[str] = None) -> str:
        """Record a lease taken against a hosted backend; returns its id.

        Called when a grant lands on a hosted device — from that moment the
        device's concurrency budget is one lease tighter, which is exactly what
        keeps a second admit from double-booking a machine that fits one build.

        ``decision_id`` is the recorded policy decision that granted it (from
        ``/fleet/admit``); the lease's outcome is appended under it when the
        lease ends. A lease without one emits no outcome.
        """
        now = self._now(now)
        with self._lease_lock:
            self._lease_seq += 1
            lease_id = f"{device_id}-{int(now * 1000)}-{self._lease_seq}"
            self.hosted_leases[lease_id] = {"device_id": device_id, "kind": kind,
                                            "owner": owner, "created": now, "last_hb": now,
                                            "decision_id": decision_id}
        return lease_id

    def hosted_heartbeat(self, lease_id: str, now: Optional[float] = None) -> bool:
        """Refresh a lease; False when unknown or already past TTL. Heartbeat is
        the leaseholder's proof of life — without it the ledger would leak
        capacity to every client that died mid-build."""
        now = self._now(now)
        with self._lease_lock:
            lease = self.hosted_leases.get(lease_id)
            if lease is None:
                return False
            if now - lease["last_hb"] <= self.hosted_lease_ttl_s:
                lease["last_hb"] = now
                return True
            del self.hosted_leases[lease_id]
        self._lease_outcome(lease, now, expired=True)
        return False

    def hosted_release(self, lease_id: str, *, caller_ok: Optional[bool] = None,
                       job_wall_s: Optional[float] = None,
                       now: Optional[float] = None) -> bool:
        """Hand a lease back. ``caller_ok``/``job_wall_s`` are what the caller
        reported about its job, if it did; they are recorded, never invented."""
        now = self._now(now)
        with self._lease_lock:
            lease = self.hosted_leases.pop(lease_id, None)
        if lease is None:
            return False
        self._lease_outcome(lease, now, expired=False, caller_ok=caller_ok,
                            job_wall_s=job_wall_s)
        return True

    def _expire_leases_locked(self, now: float) -> List[dict]:
        """Drop every lease past its TTL; returns them. Caller holds the lock and
        emits their outcomes (``_lease_outcome``) AFTER releasing it."""
        gone = []
        for lid in [lid for lid, l in self.hosted_leases.items()
                    if now - l["last_hb"] > self.hosted_lease_ttl_s]:
            gone.append(self.hosted_leases.pop(lid))
        return gone

    def _lease_outcome(self, lease: dict, now: float, *, expired: bool,
                       caller_ok: Optional[bool] = None,
                       job_wall_s: Optional[float] = None) -> None:
        """Append this lease's outcome records (Jingway design §6.3) under the
        policy decision that granted it. A lease without one — from `/admit`, or
        granted while no record stream existed — emits nothing.

        An expired lease is held until it EXPIRED (last heartbeat + TTL), not
        until whichever later request happened to reap it: reaping is lazy, and
        its timing says nothing about the job."""
        if caller_ok is True:
            self._telemetry.increment(lease.get("kind", ""), "completed")
        elif caller_ok is False:
            self._telemetry.increment(lease.get("kind", ""), "failed")
        if job_wall_s is not None:
            self._telemetry.record_latency(lease.get("kind", ""), job_wall_s)
        rt = self.policy_runtime
        did = lease.get("decision_id")
        if rt is None or not did:
            return
        end = min(now, lease["last_hb"] + self.hosted_lease_ttl_s) if expired else now
        src = "hostd.lease_expiry" if expired else "hostd.lease_release"
        # No `ts=`: the runtime stamps WALL time. `now` is this broker's lease
        # clock, which in production is `time.monotonic()` -- right for the
        # duration above (both ends on one clock), wrong as a timestamp. Passed
        # through, it wrote outcomes dated ~1970 (seconds since boot), and the
        # improver's time window never joined them to their decisions
        # (first live deploy, 2026-09-24).
        rt.record_outcome(did, "lease_held_s", max(0.0, end - lease["created"]),
                          source=src)
        rt.record_outcome(did, "lease_expired", 1.0 if expired else 0.0, source=src)
        if caller_ok is not None:
            rt.record_outcome(did, "caller_ok", 1.0 if caller_ok else 0.0, source=src)
        if job_wall_s is not None:
            rt.record_outcome(did, "job_wall_s", float(job_wall_s), source=src)

    def owner_usage(self, now: Optional[float] = None) -> Dict[str, int]:
        """Slots each owner is holding, from this broker's own lease ledger.

        Expires first, for the same reason `_hosted_placements` does: a dead
        caller cannot be relied on to release, and a quota computed over leases
        nobody is heartbeating would lock an account out of a fleet that is
        actually idle — turning a crash into an outage that outlives it.

        This ledger is the only thing that knows, which is why the quota is
        enforced here rather than in the pure scheduler: the scheduler is handed
        the count and stays a function of its inputs.
        """
        now = self._now(now)
        with self._lease_lock:
            expired = self._expire_leases_locked(now)
            out: Dict[str, int] = {}
            for l in self.hosted_leases.values():
                owner = str(l.get("owner") or "anon")
                out[owner] = out.get(owner, 0) + 1
        for l in expired:
            self._lease_outcome(l, now, expired=True)
        return out

    def leases_on(self, device_id: str, now: Optional[float] = None) -> int:
        """Live leases booked against one target. Expired ones are dropped first,
        for the same reason `owner_usage` drops them: a crashed caller cannot
        release, and counting its ghost would make a node undrainable forever.

        This is what a deprovision's busy-check reads. It is deliberately a
        COUNT and not a boolean — the refusal names the number, and "1 active
        lease" is a sentence an operator can act on where "busy" is not.
        """
        now = self._now(now)
        with self._lease_lock:
            expired = self._expire_leases_locked(now)
            n = sum(1 for l in self.hosted_leases.values()
                    if l.get("device_id") == device_id)
        for l in expired:
            self._lease_outcome(l, now, expired=True)
        return n

    def set_device_hold(self, device_id: str, reason: Optional[str]) -> None:
        """Reserve a discovered device for a human (a falsy ``reason`` releases it).
        Memory only; a hold that must survive a restart is ``hold`` in
        LIVESTACK_DEVICES."""
        if reason:
            self.device_holds[device_id] = reason
        else:
            self.device_holds.pop(device_id, None)

    def set_hosted_available(self, device_id: str, available: bool) -> None:
        """Flip the health gate hostd's prober feeds. An unhealthy backend simply
        stops being a candidate; nothing else has to know why."""
        self.hosted_available[device_id] = available

    def _hosted_placements(self, now: Optional[float] = None) -> List[Placement]:
        """Live leases per hosted device, as Placements.

        Expires first: a lease older than the TTL is a dead leaseholder, and
        dead capacity must come back on its own — clients that crash cannot be
        relied on to release. The survivor count feeds the planner's
        ``_hosted_has_room`` on the next snapshot.
        """
        now = self._now(now)
        with self._lease_lock:
            expired = self._expire_leases_locked(now)
            live: Dict[str, Dict[str, int]] = {}
            for l in self.hosted_leases.values():
                live.setdefault(l["device_id"], {})
                live[l["device_id"]][l["kind"]] = live[l["device_id"]].get(l["kind"], 0) + 1
        for l in expired:
            self._lease_outcome(l, now, expired=True)
        return [Placement(kind, did, leases=n)
                for did, kinds in live.items() for kind, n in kinds.items()]

    def register_peer(self, peer: Peer) -> None:
        self.peers.append(peer)
        self.roster.seed(peer_key(peer))

    def register_url(self, facade_url: str, make_peer: Callable[[str], Peer],
                     **meta) -> dict:
        """A node announcing itself. Idempotent on the facade URL, so a node
        that restarts re-registers rather than duplicating, and a broker that
        restarts refills from the nodes within one heartbeat.

        This is the path that makes starting a model server the ONLY action
        required: the node knows its own facade URL because it is serving it,
        and the broker's address is a host constant with a working default.
        """
        key = facade_url.rstrip("/")
        existing = next((p for p in self.peers if peer_key(p) == key), None)
        # Peer object first (a peer that cannot be built — e.g. a mesh:// URL
        # where meshlink is not importable — must not leave a roster row that is
        # never probed), then the roster, and only then the append: a refused
        # registration (`RosterFull`) must not leave a peer object behind that is
        # probed and planned without a roster row.
        new_peer = make_peer(key) if existing is None else None
        try:
            rec = self.roster.register(key, **meta)
        except BaseException:
            # A refused announce (`RosterFull`) must not leave the object it built
            # running: a MeshPeer owns a loop thread, an epoll fd and a socketpair,
            # and a mesh node re-announces every heartbeat. xc-tower-ubuntu fleetd,
            # 2026-12-04: 338 such loops exhausted its 1024 fds, `/fleet` stopped
            # answering, and the speech router refused every dictation.
            if new_peer is not None:
                self._close_peer(new_peer)
            raise
        if new_peer is not None:
            self.peers.append(new_peer)
        return {"peer": key, "source": rec.source,
                "state": self.roster.state_of(key),
                "peers": len(self.peers)}

    def prune_absent(self) -> List[str]:
        """Forget peers that have been gone past the prune window. Registered
        peers re-announce the moment they return; a seed is pruned only where
        the policy opts in (`MembershipPolicy.prune_seeds`), and is restored by
        the next start of the broker. An unset window disables this entirely."""
        gone = self.roster.prunable()
        rows = {r["peer"]: r for r in self.roster.snapshot()} if gone else {}
        for key in gone:
            self.roster.drop(key)
            self._forget_peer(key)
            row = rows.get(key, {})
            self._log(f"[membership] pruned absent peer: {key} "
                      f"({row.get('source', '?')}, unseen {row.get('unseen_seconds', '?')}s)")
        return gone

    def _close_peer(self, peer) -> None:
        """Release what a dropped peer object holds (a MeshPeer's loop thread and
        its fds). A RestPeer holds nothing and has no `close`. A failing close is
        logged, never raised: the peer is already out of the roster."""
        close = getattr(peer, "close", None)
        if close is None:
            return
        try:
            close()
        except Exception as exc:
            self._log(f"[membership] closing dropped peer {peer_key(peer)} failed: {exc}")

    def _forget_peer(self, key: str) -> None:
        """Drop everything kept per peer once the roster has let it go — by a
        prune, or by yielding its slot to a newcomer (`PeerRoster`)."""
        for p in self.peers:
            if peer_key(p) == key:
                self._close_peer(p)
        self.peers = [p for p in self.peers if peer_key(p) != key]
        self._last_probe_error.pop(key, None)
        self._capabilities.pop(key, None)
        self._capability_at.pop(key, None)
        self._capability_observed_at_ms.pop(key, None)
        self.probe_ms.pop(key, None)
        self._probe_degradation.pop(key, None)
        self.peer_report.pop(key, None)

    def membership_snapshot(self) -> List[dict]:
        """Roster with per-peer state, age, and the last probe error — so
        'is my TTS node gone, or did it just blip?' is answerable without
        grepping a log."""
        out = self.roster.snapshot()
        transports = {peer_key(p): getattr(p, "transport", None)
                      for p in self.peers}
        for row in out:
            err = self._last_probe_error.get(row["peer"])
            if err and row["state"] != "fresh":
                row["last_error"] = err
            ms = self.probe_ms.get(row["peer"])
            if ms is not None:
                row["probe_ms"] = round(ms, 1)
            alias = self.peer_alias.get(row["peer"])
            if alias:
                row["alias_of"] = alias
            # Join metadata (design.md "Ledger"): a peer that names its
            # transport (mesh peers do) records it on the membership row, so
            # mesh-attributable incidents are queriable without parsing URLs.
            transport = transports.get(row["peer"])
            if transport:
                row["transport"] = transport
            # The stable degradation name behind a non-fresh state, when the
            # last failure carried one: "transient tunnel-down, re-attaching"
            # and "node actually dying" must be distinguishable on the row.
            degradation = self._probe_degradation.get(row["peer"])
            if degradation and row["state"] != "fresh":
                row["degradation"] = degradation
        return out

    def sweep_leaks(self, now: Optional[float] = None) -> list:
        """Ask any peer reporting a leak to return its allocator pool.

        Runs BEFORE planning, because reclaimed memory changes what fits — a
        plan built against a card that is about to gain 14 GB would evict things
        it does not need to.

        Throttled per peer: reclaim touches the GPU executor, and hammering it
        would contend with real work. A node whose pool does not come back is
        reporting a genuine leak rather than a stale cache, and that is worth
        seeing in the log rather than retried in a tight loop.
        """
        now = now if now is not None else time.time()
        acted = []
        if not self.dispatch:
            # Reclaim is a WRITE to another process's allocator, so it belongs to
            # dispatch even though it is not a warm or an evict. An observe-only
            # broker that reclaimed would be exactly the fight this mode exists
            # to prevent — and it is the kind of exception that gets forgotten,
            # because "observe-only" reads as being about the planner.
            return acted
        for peer in self.peers:
            key = peer_key(peer)
            # Throttle BEFORE touching the peer, and skip one membership already
            # knows is gone. Both matter, and the second was found live on
            # 2026-09-05: `peer.leak` is a property that HTTP-GETs /residence, so
            # on a down peer it raised before `_last_reclaim` was ever stamped —
            # and the throttle was therefore never armed. The result was one
            # "reclaim failed" line every reconcile tick, for as long as the peer
            # stayed down: chipgen on this host was printing ~17k lines a day.
            # That is precisely the 92,089-line shape membership was built to
            # end, resurrected on a path membership did not cover.
            wait = self._reclaim_backoff.get(key, self.reclaim_interval_s)
            if now - self._last_reclaim.get(key, 0.0) < wait:
                continue
            if self.roster.state_of(key) != "fresh":
                continue
            self._last_reclaim[key] = now
            try:
                leak = getattr(peer, "leak", None)
                if not leak:
                    continue
                result = peer.reclaim() or {}
                freed = int(result.get("freed_bytes", 0))
                unexplained = int(leak.get("unexplained_bytes", 0))
                acted.append({"peer": key, "freed_bytes": freed,
                              "unexplained_bytes": unexplained})
                changed = unexplained != self._reclaim_last_leak.get(key)
                self._reclaim_last_leak[key] = unexplained
                if freed > 0 or changed:
                    # Something happened: say so, and ask again on the normal
                    # cadence — the next attempt may well recover more.
                    self._reclaim_backoff[key] = self.reclaim_interval_s
                    print(f"[yakgrid] reclaim peer={key} unexplained="
                          f"{unexplained / 1e9:.1f}GB freed={freed / 1e9:.1f}GB",
                          flush=True)
                else:
                    # Nothing came back and nothing moved. Asking again in two
                    # minutes will produce the same nothing, so double the wait
                    # and stop narrating it. `fragmented` in the node's own leak
                    # report is what says WHY it cannot come back.
                    wait = min(self.reclaim_backoff_max_s, wait * 2)
                    self._reclaim_backoff[key] = wait
                    if wait >= self.reclaim_backoff_max_s:
                        pass          # capped: already said, do not say it again
                    else:
                        print(f"[yakgrid] reclaim peer={key} returned nothing of "
                              f"{unexplained / 1e9:.1f}GB (fragmented="
                              f"{int(leak.get('fragmented_bytes', 0)) / 1e9:.1f}GB)"
                              f" — retrying in {wait:.0f}s", flush=True)
            except Exception as exc:
                print(f"[yakgrid] reclaim failed peer={getattr(peer, 'base', '?')}: {exc}", flush=True)
        return acted

    # -- world assembly (soft state: re-snapshot peers every time) ------------
    def snapshot(self, requests: Optional[List[Request]] = None,
                 last_evicted_at: Optional[Mapping[str, float]] = None,
                 device_lease_id: Optional[str] = None) -> WorldState:
        if self.dispatch:
            return self._snapshot(requests, last_evicted_at, device_lease_id)
        with self._fleet_read_lock:
            populated = bool(self.peers)
            world = self._snapshot(requests, last_evicted_at, device_lease_id)
            if populated:
                self._fleet_inventory_observed = True
            return world

    def ensure_first_inventory(self) -> bool:
        """Publish unit inventory only after one completed observer snapshot.

        Capability alone does not identify a peer's model. Never wait on an
        observation already in progress, as its peer can query the fleet.
        """
        if self.dispatch or self._fleet_inventory_observed or not self.peers:
            return True
        if not self._fleet_read_lock.acquire(blocking=False):
            return self._fleet_inventory_observed
        try:
            if not self._fleet_inventory_observed:
                self._snapshot(None, None, None)
                self._fleet_inventory_observed = True
            return True
        finally:
            self._fleet_read_lock.release()

    def _snapshot(self, requests, last_evicted_at, device_lease_id):
        # Keyed by (kind, peer) so two nodes serving one kind on one host are
        # both recorded rather than the second being dropped by a setdefault.
        # Folded to the planner's per-kind map by aggregate_units() below.
        per_peer_units: Dict[Tuple[str, str], Unit] = {}
        # Peers that answered THIS cycle. Planning also counts a silent peer's remembered
        # units (`_remembered_peer`); the catalog must not, or a stopped node re-lists a
        # retired unit for its whole suspect window (zz-whitby 2026-12-19: GLM-OCR came
        # back after retirement and hostd's weight healer re-fetched 13 GB of weights).
        answered: set = set()
        placements: List[Placement] = []
        discovered: Dict[str, str] = {}     # device_id -> host_id (federated discovery)
        measured: Dict[str, Dict[str, float]] = {}        # device_id -> measured free
        measured_caps: Dict[str, Dict[str, float]] = {}   # device_id -> measured capacity
        # Registered peers first, so de-duplication below is deterministic AND
        # keeps the address the node itself announced over an operator's guess at
        # one. Iterating self.peers in list order would let a localhost seed win
        # on one host and lose on the next.
        seen_nodes: Dict[str, str] = {}
        # (kind, device) the node that owns the worker says is neither resident
        # nor loading: an in-flight load there is over (`_in_flight_placements`).
        settled: set = set()
        self.peer_alias = {}
        ordered = sorted(self.peers, key=self._probe_order)
        # THE DUPLICATE MUST BE RESOLVED BEFORE THE PROBE, not after it.
        #
        # The live de-duplication below reads `p.node_id`, which requires the
        # probe to have succeeded. When one of the two aliases for a node FAILS
        # its probe, the unreachable branch adds that alias's remembered
        # placements and `continue`s — never reaching the live check — while
        # the other alias adds the same node's live placements. One node is
        # then counted twice.
        #
        # Measured on node-a, 2026-09-18: `llm_small` and `ocr_ovis2`
        # each appeared twice on device a46c4c2e, a 24 GB card, so the planner
        # could not fit `llm_title` (15.3 GB) and answered every request for a
        # 27B with "could not place it on any device". The node's facade blocks
        # while it serves, so the flaky probe is not an edge case: it is what
        # a busy node looks like.
        #
        # So an alias is settled from the node ids already LEARNED, before any
        # probe this cycle, and a peer that is not the canonical key for its
        # node is skipped whole — no live placements, no remembered ones.
        canonical: Dict[str, str] = {}
        for peer in ordered:
            known = self._node_id_seen.get(peer_key(peer))
            if known:
                canonical.setdefault(known, peer_key(peer))
        registrations = dict(self.roster._records) if not self.dispatch else {}

        def due():
            seen = set()
            for p in ordered:
                key = peer_key(p)
                known_nid = self._node_id_seen.get(key)
                if known_nid and canonical.get(known_nid) not in (None, key):
                    self.peer_alias[key] = canonical[known_nid]
                    continue
                if key in seen:
                    continue
                seen.add(key)
                registration = registrations.get(key)
                if not self.dispatch and (registration is None or
                                          self.roster._records.get(key) is not registration):
                    continue
                if self.roster.due_for_probe(key):
                    yield key, p, registration

        def record(key, result, registration):
            if not self.dispatch and self.roster._records.get(key) is not registration:
                return False
            if isinstance(result, FailedProbe):
                self._last_probe_error[key] = result.detail
                self.roster.mark_probed(key)
                # A named mesh refusal demotes immediately. Retain placements
                # until mia and use the existing accelerated re-probe cadence.
                if result.degradation is not None:
                    self._probe_degradation[key] = result.degradation
                    self.roster.mark_degraded(key, probe_every_s=self.mesh_suspect_probe_s)
            else:
                self._record_probe_ms(key, result.elapsed_ms)
                self.roster.mark_seen(key)
                self._probe_degradation.pop(key, None)
            return True

        for key, p, registration, result in observations(due(), record, dispatch=self.dispatch):
            if not self.dispatch and self.roster._records.get(key) is not registration:
                continue
            if isinstance(result, FailedProbe):
                # UNREACHABLE IS NOT EMPTY. Dropping the peer dropped its
                # PLACEMENTS too, so the planner concluded its card held nothing
                # and re-placed units that were sitting right there. On this host
                # a node's facade blocks while it loads or serves a big model —
                # precisely when it holds the most — so one missed probe warmed a
                # second 21.7 GB copy of a 27B onto the other card.
                #
                # Capacity was never the issue (the comment above is right: the
                # surviving peers' measured_free still counts this one's VRAM).
                # RESIDENCY was, and it needs the opposite default: keep what it
                # last held until the roster gives up on it.
                remembered = self._remembered_peer(key)
                if remembered is not None:
                    per_peer_units.update({(k, key): u for k, u in remembered["units"].items()})
                    placements.extend(remembered["placements"])
                    for pl in remembered["placements"]:
                        discovered.setdefault(pl.device_id, self._remembered_host(key))
                continue
            peer_units, peer_placements = result.units, result.placements
            # Last good read, so a peer that stops ANSWERING is not mistaken for
            # a peer that stops HOLDING. See `_remembered_peer`.
            try:
                absent = frozenset(p.authoritative_absent())
            except Exception:
                absent = frozenset()          # a Peer need not implement it
            peer_placements = self._with_recently_resident(
                peer_units, peer_placements, self._clock() if self._clock else 0.0, key,
                absent=absent)
            try:
                cards = tuple(getattr(p, "device_candidates", None) or (p.device_id,))
                settled.update((kind, d) for kind in p.settled_absent() for d in cards)
            except Exception:
                pass                          # a Peer need not implement it
            try:
                # A load its node says is running and this broker has no record of
                # (it restarted, or the node warmed under a grant itself) is in
                # flight from now: the ledger is rebuilt from what nodes report.
                stamp = self._clock() if self._clock else 0.0
                for kind, devices in (p.loading_units() or {}).items():
                    devices = tuple(devices) or (p.device_id,)
                    if any((kind, d) in self._in_flight for d in devices):
                        continue
                    for d in devices:
                        self._in_flight[(kind, d)] = (stamp, getattr(p, "host_id", "") or "")
                        if len(devices) > 1:
                            self._span_of[(kind, d)] = (devices, {})
                    self._log(f"[ledger] adopted a load {kind}@{devices[0]} its node reports running")
            except Exception:
                pass                          # a Peer need not implement it
            try:
                served = {u["kind"]: int(u["served_count"]) for u in ((p._s() or {}).get("units") or [])
                          if isinstance(u, dict) and u.get("served_count") is not None}
            except Exception:
                served = {}                   # a Peer need not report it
            peer_placements = self._stamp_lifecycle(
                key, peer_placements, self._clock() if self._clock else 0.0, served)
            self._last_good[key] = {"units": peer_units, "placements": peer_placements}
            answered.add(key)
            try:
                if p.node_id:
                    # Remembered across cycles so the alias survives a probe
                    # failure — see the pre-pass above.
                    self._node_id_seen[key] = p.node_id
            except Exception:
                pass                      # a Peer need not report one
            # THE SAME SERVER, REACHED TWICE. A broker seeded with
            # http://127.0.0.1:8766 and announced to as http://100.64.215.1:8766
            # holds two peers for one process, and counted its units twice: one
            # polytts became two resident voxcpm, two polyasr became three asr,
            # and the planner modelled 35 GB of units on a 24 GB card (measured
            # 2026-09-08 on node-a, where it had been true for days).
            # Every host that seeds localhost AND runs announcing nodes had it.
            #
            # The duplicate is ALIASED, not pruned: a seed is an operator saying
            # this ought to exist, and the roster's rule is that an absence stays
            # a row. It keeps its row with `alias_of`; it just stops being
            # counted as a second machine's worth of memory.
            nid = None
            try:
                nid = p.node_id
            except Exception:
                pass                      # a Peer need not report one
            if nid:
                first = seen_nodes.get(nid)
                if first is not None and first != key:
                    self.peer_alias[key] = first
                    continue
                seen_nodes[nid] = key
            for kind, unit in peer_units.items():
                per_peer_units[(kind, key)] = unit
            # Where this peer lives, so a unit can be constrained to devices
            # that actually have a node serving it (see `aggregate_units`).
            try:
                self._peer_device[key] = p.device_id
                self._peer_candidates[key] = tuple(
                    getattr(p, "device_candidates", None) or (p.device_id,))
            except Exception:
                pass
            placements.extend(peer_placements)
            # Keep what this peer just said for the fleet view: WHICH units are
            # resident (the folded world state only carries how many), which are
            # working, and what the process and host hold. Stamped with the wall
            # clock it was read at, because a view that cannot say how old it is
            # presents a peer that stopped answering as one that is idle.
            rep = {"at": time.time(),
                   "resident": {pl.kind: bool(pl.busy) for pl in peer_placements}}
            try:
                rep.update(p.report())
            except Exception:
                pass                      # a Peer need not implement it
            self.peer_report[key] = rep
            try:
                self._claim_host(discovered, p.device_id, p.host_id, key, primary=True)
                # Backfill the roster from what the peer actually reports. A
                # registration states only where to reach the node; the device
                # it occupies is the node's own fact, learned by asking it.
                rec = self.roster._records.get(key)
                if rec is not None:
                    rec.device_id, rec.host_id = p.device_id, p.host_id
            except Exception:
                pass
            try:
                mem = p.device_memory()
                if mem:
                    measured[p.device_id] = mem
            except Exception:
                pass
            # A node that can start its worker on several cards reports each
            # card's memory, so a card no other node calls its own is still in
            # the world, measured, and not a default guess.
            try:
                for did, mem in (p.candidate_memory() or {}).items():
                    self._claim_host(discovered, did, p.host_id, key, primary=False)
                    if mem.get("free"):
                        measured.setdefault(did, dict(mem["free"]))
                    if mem.get("capacity"):
                        measured_caps.setdefault(did, dict(mem["capacity"]))
            except Exception:
                pass
            try:
                cap = p.device_capacity()
                if cap:
                    measured_caps[p.device_id] = cap
            except Exception:
                pass
        now = self._clock() if self._clock else 0.0
        # What each peer said, kept for the fleet view and for anyone asking
        # "which node reported this kind" — a question the folded map cannot
        # answer.
        self.peer_units = per_peer_units
        if self.dispatch and self.catalog is not None:
            # The unit catalog (read-only, fleet placement increment 1): what this host serves.
            try:
                # How each node starts its worker (`launch` in its residence report), so a
                # catalog row can generate a process node elsewhere (catalog_node.py).
                launches = {str(getattr(p, "base", "")).rstrip("/"):
                            (getattr(p, "_snap", None) or {}).get("launch") for p in self.peers}
                self.catalog.observe(
                    (kind, unit, discovered.get(self._peer_device.get(key)) or self.host_id or "",
                     key, launches.get(str(key).rstrip("/")))
                    for (kind, key), unit in per_peer_units.items() if key in answered)
            except Exception as e:                      # never stops planning
                self._log(f"[catalog] observe failed: {type(e).__name__}: {e}")
        units = aggregate_units(per_peer_units, self._peer_device, self._peer_candidates)
        # Config-declared kinds (a hosted backend has no peer to report them).
        # Peers stay authoritative for the kinds they DO report.
        for kind, u in self.extra_units.items():
            units.setdefault(kind, u)
        units = self._without_faulty_services(units, placements)
        # A hosted device has no peer reporting placements either — the broker's
        # own ledger is the only account of how full it is.
        placements.extend(self._hosted_placements(now))
        placements.extend(self._in_flight_placements(placements, now, units, settled))
        # Keep a card we are loading onto in the world even if its node stopped
        # answering mid-load (see `_in_flight_devices`). `setdefault`: a peer
        # that IS answering stays authoritative for its own device.
        for _did, _host in self._in_flight_devices().items():
            discovered.setdefault(_did, _host)
        self._note_demand(requests or (), now)
        resolved = self._resolve_devices(discovered, measured_caps)
        hosts, host_reserve = self._host_pools(
            units, placements, {d.id: d.host_id for d in resolved})
        device_leases = {
            record["device_id"]: self.exclusive_store.state(record["device_id"])
            for record in self.exclusive_store.active()
        }
        if device_lease_id is not None:
            lease = self.exclusive_store.get_lease(device_lease_id)
            if (lease is not None and lease["state"] == "exclusive"
                    and lease["expires_at"] > now):
                device_leases.pop(lease["device_id"], None)
        # A drain waits for a busy tenant to finish its work, so that tenant's
        # own admission must not be fenced by the drain: a worker that counts a
        # job as in flight from the moment it accepts it, and only then asks to
        # run it, would otherwise hold the drain while the drain refuses it.
        # Observed 2026-11-04 on node-a: a drama3 TTS job was refused
        # 118 times (59 min) while a FLUX drain of a46c4c2e waited on drama3's
        # `busy`, until the FLUX caller's 3600 s window ran out. Only a DRAINING
        # device opens, and only to a unit already resident and busy there.
        busy_kinds = {(p.kind, p.device_id) for p in placements if p.busy}
        for request in requests or ():
            for device_id, record in list(device_leases.items()):
                if (record.get("state") == "draining"
                        and self._serves_on(request, device_id, busy_kinds, units)):
                    device_leases.pop(device_id)
        world = WorldState(devices=tuple(resolved),
                           units=units,
                           placements=tuple(placements), requests=tuple(requests or ()),
                           now=now, last_evicted_at=dict(last_evicted_at or {}),
                           measured_free=measured,
                           hosts=hosts, host_reserve=host_reserve,
                           demand=self.demand(now), device_leases=device_leases)
        return self._reconcile(world)

    def _reconcile(self, world: WorldState) -> WorldState:
        """Square the reservation ledger with this snapshot's readings, and hand the
        planner what the ledger holds outside the plan (`WorldState.held`) and the
        measured load times (`WorldState.load_s`)."""
        from .planner import _World, _device_dims
        try:
            w = _World(world)
            held = {}
            for d in world.devices:
                kinds = {p.kind for p in world.placements
                         if p.device_id == d.id and not p.loading}
                explained = float(_device_dims(w.used(d.id)).get("vram_bytes", 0.0))
                meas = (world.measured_free or {}).get(d.id)
                self.reservations.reconcile(d.id, d.capacity, meas, explained, kinds, world.now)
                h = self.reservations.held(d.id, measured=bool(meas))
                if h:
                    held[d.id] = h
            self._footprint_events()
            return replace(world, held=held, load_s=dict(self.reservations.load_s))
        except Exception as e:                  # the ledger must never stop planning
            self._log(f"[ledger] reconcile failed: {type(e).__name__}: {e}")
            return world

    def _footprint_events(self) -> None:
        """Ledger events from what the nodes report (openspec 1.1/1.4). `footprint`: a
        unit's footprint changed (a new measured or stated sample). `footprint_discrepancy`:
        a resident unit holds more or less than its footprint, by more than the ledger
        tolerance, on the cards its node measured (`held`). Each is recorded once per change,
        not on every plan."""
        seen = self.__dict__.setdefault("_footprint_seen", {})
        apart = self.__dict__.setdefault("_footprint_apart", {})
        tol = self.reservations.tolerance_bytes
        for peer in list(self.peers):
            snap = getattr(peer, "_snap", None) or {}
            where = getattr(peer, "base", None) or str(id(peer))
            for row in snap.get("units") or []:
                kind = row.get("kind")
                fp = row.get("footprint")
                fp = float((fp or {}).get("vram_bytes", 0) if isinstance(fp, dict) else (fp or 0))
                device = row.get("device_id") or snap.get("device_id") or ""
                key = (where, kind)
                prev = seen.get(key)
                seen[key] = fp
                if prev is not None and abs(prev - fp) > 1:
                    self.reservations.event(
                        "footprint", device,
                        f"{kind}: {prev / 1e9:.2f} -> {fp / 1e9:.2f} GB "
                        f"({row.get('footprint_source', 'declared')})",
                        unit=kind, from_bytes=prev, to_bytes=fp,
                        source=row.get("footprint_source", "declared"))
                held = row.get("held") if row.get("resident") else None
                if not held or not fp:
                    apart.pop(key, None)
                    continue
                total = float(sum(held.values()))
                diff = total - fp
                if abs(diff) <= tol:
                    apart.pop(key, None)
                    continue
                last = apart.get(key)
                if last is not None and (last > 0) == (diff > 0) and abs(last - diff) <= tol:
                    continue
                apart[key] = diff
                top = max(held, key=held.get)
                self.reservations.event(
                    "footprint_discrepancy", top,
                    f"{kind} holds {total / 1e9:.2f} GB, footprint {fp / 1e9:.2f} GB "
                    f"({diff / 1e9:+.2f} GB)",
                    unit=kind, held={d: float(b) for d, b in held.items()},
                    footprint_bytes=fp, difference_bytes=diff)

    # -- demand ----------------------------------------------------------------
    #
    # What the planner needs to separate two models is not a rule saying so; it
    # is the fact that BOTH are being asked for. `requests` alone cannot say
    # that — it is only what is admissible this instant, and a queue of a
    # thousand alternating jobs looks the same as one job. So the broker keeps
    # a decayed count per kind: every request seen adds 1, and the whole tally
    # halves every `demand_half_life_s`. Recent history and what is queued right
    # now end up in one number, which is what the placement cost multiplies a
    # sibling's reload cost by.
    demand_half_life_s: float = 300.0

    def _note_demand(self, requests, now: float) -> None:
        if not hasattr(self, "_demand"):
            self._demand: Dict[str, float] = {}
            self._demand_at = now
        # Decay first, so a burst long past stops counting even if nothing new
        # arrives to trigger an update.
        dt = max(0.0, now - getattr(self, "_demand_at", now))
        if dt > 0 and self._demand:
            factor = 0.5 ** (dt / max(self.demand_half_life_s, _EPS_TIME))
            for k in list(self._demand):
                self._demand[k] *= factor
                if self._demand[k] < 1e-3:
                    del self._demand[k]
        self._demand_at = now
        for r in requests:
            if not r.kind:
                continue
            self._demand[r.kind] = self._demand.get(r.kind, 0.0) + 1.0

    def demand(self, now: Optional[float] = None) -> Dict[str, float]:
        """Decayed per-kind demand: recent history plus what is queued now."""
        if not hasattr(self, "_demand"):
            return {}
        return dict(self._demand)

    # -- dispatch -------------------------------------------------------------
    def _peer_for(self, kind: str, device_id: str, holding: bool = False) -> Optional[Peer]:
        """The peer that offers `kind` on this card. Two may (polyasr and its first-speaker
        service both offer `asr_first_speaker`), so an eviction asks for the one `holding` it:
        sent to the other, it answers 200, frees nothing and is sent again until the lease
        times out (zz-tower0, 2027-01-01)."""
        offers = None
        for p in self.peers:
            try:
                if ((p.device_id == device_id
                     or device_id in (getattr(p, "device_candidates", None) or ()))
                        and kind in p.units()):
                    if not holding or any(pl.kind == kind and pl.device_id == device_id
                                          for pl in p.placements()):
                        return p
                    offers = offers or p
            except Exception:
                # A down/erroring peer must not break dispatch of an action bound for
                # a healthy peer sharing the same device — skip it.
                continue
        return offers

    def _in_flight_placements(self, known: List[Placement], now: float,
                              units: Mapping[str, Unit],
                              settled: "frozenset | set" = frozenset()) -> List[Placement]:
        """Loads we dispatched that no peer reports as resident yet.

        Reconciled against what the peers just said, so the ledger cannot drift:
        a unit that has ARRIVED is dropped (the real placement supersedes it),
        and one that has neither arrived nor expired is handed to the planner as
        a placement marked `loading` — it holds the card, it cannot serve yet,
        and it is emphatically not a reason to start another copy.

        A kind no peer declares any more is skipped: the planner indexes units
        by kind and a placement for an unknown one is a KeyError, which on a
        single-node host is every cycle while that node is loading.
        """
        arrived = {(pl.kind, pl.device_id) for pl in known}
        out: List[Placement] = []
        for key, (at, _host) in list(self._in_flight.items()):
            if key in arrived:
                del self._in_flight[key]            # the load finished
                self.reservations.arrived(key[0], key[1], now - at)
                continue
            if key in settled and now - at > IN_FLIGHT_SETTLE_S and key not in self._dispatching:
                # The node that starts and stops the worker says no load is running
                # and the unit is not there: the load ended without arriving (the
                # warm failed after this broker stopped waiting on it). Kept, it held
                # the card and the plan it was made on for `in_flight_ttl_s`: a
                # facade's retry was granted the same too-small split twice, and the
                # stale `loaded_at` let flash_next evict the second attempt as a
                # 9.5-minute-old load (xc-tower-ubuntu 2026-12-02 08:09-08:11).
                self._log(f"[hostbroker] in-flight {key[0]}@{key[1]} ended without "
                          f"arriving (its node reports it neither resident nor loading)")
                del self._in_flight[key]
                continue
            if now - at > self.in_flight_ttl_s:
                # Stale: the load died, or the unit was evicted elsewhere. Let
                # the planner place it again rather than reserve a card forever.
                self._log(f"[hostbroker] in-flight {key[0]}@{key[1]} expired after "
                          f"{self.in_flight_ttl_s:.0f}s without becoming resident")
                del self._in_flight[key]
                continue
            if key[0] not in units:
                continue
            span, share = self._span_of.get(key, ((), {}))
            # A load still arriving has served nothing: protected until it has
            # (planner `_protected`), not just for min_residency_s. xc-tower-ubuntu
            # 2026-12-02 07:26:41: a FLUX load was evicted 65 s in, before it served.
            out.append(Placement(key[0], key[1], loaded_at=at, loading=True,
                                 span=span, share=share, served=False,
                                 reserved=dict(self.reservations.reserved.get(key) or {})))
        for key in list(self.reservations.reserved):
            if key not in self._in_flight:
                self.reservations.unreserve(*key)          # it ended, one way or another
        return out

    def _with_recently_resident(self, units: Mapping[str, Unit],
                                placements: List[Placement], now: float,
                                key: str = "",
                                absent: frozenset = frozenset()) -> List[Placement]:
        """A unit that was resident a moment ago and is reported absent NOW has
        almost certainly not gone anywhere.

        A node answers "is it resident?" with a 2-second health probe against its
        own model server, so a unit that is merely busy — generating, or blocked
        behind a sibling's load — reports absent. Acting on one such sample is
        enough to warm a second copy of a 21.7 GB model onto the other card,
        which is the failure this whole area keeps producing in new disguises.

        So residency is STICKY for `residency_grace_s`: a disappearance must
        persist to be believed. A real eviction is confirmed within a cycle or
        two, and one this broker ordered is forgotten immediately (see the Evict
        dispatch), so nothing here delays a deliberate one.

        **The memory belongs to the PEER that reported it.** It used to be keyed
        by `(kind, device)` alone, and the check for "does this peer serve it"
        was the unit NAME — so on a host whose two LLM nodes read one units
        file, both declare `llm_small`, and the node holding nothing re-asserted
        the other node's copy on the other node's card. Measured on
        node-a 2026-09-18: `llm_small` and `ocr_ovis2` each appeared
        twice on one 24 GB card, the planner could not fit the 15.3 GB 27B
        beside two phantoms, and answered every request for it with "could not
        place it on any device" — which reaches the feed as
        `AI_APICallError: Service Unavailable` and fails every scene plan.
        """
        here = {(pl.kind, pl.device_id) for pl in placements}
        for kind, did in here:
            self._resident_at[(key, kind, did)] = now
        for pl in placements:
            if pl.span:
                self._span_of[(pl.kind, pl.device_id)] = (pl.span, dict(pl.share))
        out = list(placements)
        for (peer_of, kind, did), at in list(self._resident_at.items()):
            if peer_of != key:
                continue                        # another node's memory
            if (kind, did) in here:
                continue
            if kind in absent:
                # The node that owns the process says the unit is gone (it reclaimed
                # an idle worker). Remembering it resident made the broker GRANT
                # without dispatching a warm for 90 s -- the provider then refused
                # "grant did not warm this provider" (observed 2026-11-06 00:50Z).
                del self._resident_at[(peer_of, kind, did)]
                continue
            if kind not in units:
                continue                        # this peer does not serve it
            if now - at > self.residency_grace_s:
                del self._resident_at[(peer_of, kind, did)]
                continue
            span, share = self._span_of.get((kind, did), ((), {}))
            out.append(Placement(kind, did, loaded_at=at, span=span, share=share))
        return out

    def _stamp_lifecycle(self, key: str, placements: List[Placement], now: float,
                         served: "Mapping[str, int]") -> List[Placement]:
        """Each placement as the planner needs it for its residency floor:
        `loaded_at` when this broker first saw it resident (a node's report
        carries no load time, so it read 0.0 -- "loaded long ago" -- and
        `min_residency_s` never protected a reported unit: flash_next was evicted
        2 s after a 57 s load on xc-tower-ubuntu, 2026-12-02), `served` once the
        node's `served_count` rises (or it is seen busy), and `last_busy_at`."""
        out, present = [], set()
        # A unit already resident when this broker STARTED was loaded some time
        # ago (a broker restart must not shield every resident unit as a fresh
        # load): within LIFE_WARMUP_S of its first stamp, a new entry keeps the
        # old floor. Not per peer key: one node is reachable under two keys
        # (its registered URL and mesh://), and a unit first reported under the
        # second key read as "present at first look", loaded_at 0.0, and was
        # evicted 2 s into its load (xc-tower-ubuntu 05:47:24, 2026-12-02).
        if self._life_t0 is None:
            self._life_t0 = now
        warming = now - self._life_t0 < LIFE_WARMUP_S
        for pl in placements:
            # One entry per unit and card, whichever key reports it.
            k = (pl.kind, pl.device_id)
            present.add(k)
            st = self._life.get(k)
            count = served.get(pl.kind)
            if st is None:
                st = self._life[k] = ({"since": pl.loaded_at, "served": True, "last_busy": 0.0,
                                       "count": count, "peer": key} if warming else
                                      {"since": now, "served": False, "last_busy": 0.0,
                                       "count": count, "peer": key})
            if pl.busy or (count is not None and st["count"] is not None and count > st["count"]):
                st["served"], st["last_busy"] = True, now
            st["count"] = count
            out.append(replace(pl, loaded_at=pl.loaded_at or st["since"],
                               served=st["served"], last_busy_at=st["last_busy"]))
        for k in [k for k, st in self._life.items() if st.get("peer") == key and k not in present]:
            del self._life[k]
        return out

    def _remembered_peer(self, key: str) -> "Optional[dict]":
        """What this peer last reported, while it is still plausibly there.

        The roster already models "plausibly there" — fresh, then suspect, then
        mia — so this defers to it rather than inventing a second timer. Once a
        peer is MIA the memory is dropped and its card is genuinely free again;
        until then, a peer that did not answer is assumed to still hold what it
        held, because on this fleet the commonest reason a node goes quiet is
        that it is busy with the very model it holds.
        """
        if self.roster.state_of(key) == MIA:
            self._last_good.pop(key, None)
            return None
        return self._last_good.get(key)

    def _remembered_host(self, key: str) -> str:
        rec = self.roster._records.get(key)
        return getattr(rec, "host_id", "") or ""

    def _in_flight_devices(self) -> Dict[str, str]:
        """device_id -> host_id for cards holding a load we dispatched.

        A NODE GOES SILENT WHILE IT LOADS. yakgrid-llm's facade blocks on a cold
        start ("facade stopped answering"), so the peer that is busy loading
        drops out of discovery — and with it the only evidence its card exists.
        The in-flight placement was then discarded as belonging to an unknown
        device, the planner saw no copy anywhere, and warmed a second one on the
        card that was still answering. Remembering the device is what makes
        remembering the load mean anything.
        """
        return {did: host for (_kind, did), (_at, host) in self._in_flight.items()}

    def use_exclusive_store(self, store) -> None:
        self.exclusive_store.close()
        self.exclusive_store = store

    @staticmethod
    def _exclusive_result(record: dict, blockers=None) -> dict:
        granted = record.get("state") == "exclusive"
        return {
            "granted": granted,
            "exclusive_device": True,
            "device_id": record["device_id"],
            "lease_id": record.get("lease_id") if granted else None,
            "request_id": record["request_id"],
            "state": record["state"],
            "free_bytes": record.get("free_bytes"),
            "min_free_bytes": record["min_free_bytes"],
            "blockers": record.get("blockers") if blockers is None else blockers,
            "reason": record.get("reason"),
        }

    def _exclusive_block(self, record: dict, blockers, terminal=False, terminal_state="failed"):
        now = self._now()
        record = self.exclusive_store.blockers(record["request_id"], blockers, now)
        if terminal:
            record = self.exclusive_store.fail(record["request_id"], blockers[0]["type"], now, terminal_state)
        with self._exclusive_condition:
            self._exclusive_condition.notify_all()
        return record

    def _exclusive_victims(self, record: dict, world, candidates, now: float) -> list:
        """The idle tenants a lease drain must evict, as ``(placement, why)``.

        Only enough to bring the device's MEASURED free bytes up to
        ``min_free_bytes``: none when it already meets it (an exclusive lease
        does not empty a card, it needs room). Fewest victims first: a single
        tenant that covers the remaining deficit (the smallest such) beats
        several, else the largest goes and the search continues. Tenants inside
        their ``keep_warm_s`` window are a SOFT preference, not a pin: they are
        considered only after every other idle tenant, so they are evicted when
        the others cannot cover the deficit. Free bytes unmeasured -> every
        candidate is evicted (the old behaviour).
        """
        device_id = record["device_id"]
        measured = (world.measured_free or {}).get(device_id)
        free = int(measured["vram_bytes"]) if measured and "vram_bytes" in measured else None
        need = int(record["min_free_bytes"])

        def footprint(p):
            return float((world.units[p.kind].footprint or {}).get("vram_bytes", 0))

        def warm(p):
            window = world.units[p.kind].keep_warm_s
            last = max(self._granted_at.get((p.kind, device_id), float("-inf")), p.loaded_at)
            return window > 0 and now - last < window

        if free is None:
            chosen = list(candidates)
        elif free >= need:
            return []
        else:
            deficit = float(need - free)
            chosen = []
            for tier in ([p for p in candidates if not warm(p)], [p for p in candidates if warm(p)]):
                tier = sorted(tier, key=footprint)
                while tier and deficit > 0:
                    pick = next((p for p in tier if footprint(p) >= deficit), tier[-1])
                    tier.remove(pick)
                    chosen.append(pick)
                    deficit -= footprint(pick)
        return [(p, {
            "reason": (f"lease {record.get('lease_id')} on {device_id} needs {need} B free, "
                       f"{'unmeasured' if free is None else f'{free} B free'}; "
                       f"victim {p.kind} footprint {int(footprint(p))} B"
                       f"{' (keep-warm, no other victim sufficed)' if warm(p) else ''}"),
            "lease_id": record.get("lease_id"), "device_id": device_id,
            "needed_bytes": need, "free_bytes": free,
            "footprint_bytes": int(footprint(p)), "keep_warm": warm(p),
        }) for p in chosen]

    def _emit_lease_drain_evict(self, record: dict, placement, why: dict) -> None:
        self._emit(Decision(
            emitter=self.emitter, emitter_id=self.emitter_id,
            kind=placement.kind, decision="evict", chosen=placement.kind,
            reason="lease-drain: " + why["reason"], dispatched=self.dispatch,
            outcome=dict(why, request_id=record["request_id"])))

    def _drive_exclusive(self, record: dict) -> dict:
        if record["state"] in {"released", "failed", "timeout"}:
            return record
        now = self._now()
        out = record["state"] == "draining" and self.device_out(record["device_id"])
        if out:
            return self._exclusive_block(record, [{"type": "device_fault", "detail": out}], terminal=True)
        if record["state"] == "draining" and record["expires_at"] <= now:
            blockers = record.get("blockers") or [{"type": "timeout", "detail": "exclusive acquisition timed out"}]
            return self._exclusive_block(record, blockers, terminal=True, terminal_state="timeout")
        if record["state"] == "exclusive":
            return record
        world = self.snapshot()
        device_id = record["device_id"]
        placements = [p for p in world.placements if p.device_id == device_id]
        # Read after the lease is in the store: `share_card` claims first and then looks for
        # a lease, so one of the two always sees the other.
        blockers = [{"type": "shared_job", "owner": job["owner"]}
                    for job in self.reservations.shares_on(device_id, now)]
        victims = []
        for placement in placements:
            unit = world.units.get(placement.kind)
            if unit is None:
                blockers.append({"type": "peer_unavailable", "kind": placement.kind})
            elif placement.loading:
                blockers.append({"type": "in_flight", "kind": placement.kind})
            elif unit.residency == Residency.HARD_PIN:
                blockers.append({"type": "hard_pin", "kind": placement.kind})
            elif placement.busy:
                blockers.append({"type": "busy", "kind": placement.kind})
            elif now - self._granted_at.get((placement.kind, device_id), float("-inf")) < self.grant_hold_s:
                blockers.append({"type": "granted", "kind": placement.kind})
            elif now - placement.loaded_at < unit.min_residency_s and record["state"] != "expired_draining":
                blockers.append({"type": "residency_floor", "kind": placement.kind})
            else:
                victims.append(placement)
        if blockers:
            if any(block["type"] == "hard_pin" for block in blockers):
                return self._exclusive_block(record, blockers, terminal=True)
            window = self._exclusive_windows.get(record["request_id"])
            if (window is not None and record["state"] == "draining"
                    and all(block["type"] in SELF_CLEARING_BLOCKERS for block in blockers)):
                record = self.exclusive_store.extend_drain(
                    record["request_id"], min(now + record["wait_timeout_s"], window), now)
            return self._exclusive_block(record, blockers)
        if victims:
            victims = self._exclusive_victims(record, world, victims, now)
        if victims:
            try:
                for placement, why in victims:
                    peer = self._peer_for(placement.kind, device_id, holding=True)
                    if peer is None:
                        return self._exclusive_block(record, [{"type": "peer_unavailable", "kind": placement.kind}])
                    self._log(f"[hostbroker] lease-drain evict {placement.kind}@{device_id}: {why['reason']}")
                    peer.evict(placement.kind)
                    self._emit_lease_drain_evict(record, placement, why)
                    self._in_flight.pop((placement.kind, device_id), None)
                    for remembered in [key for key in self._resident_at
                                       if key[1] == placement.kind and key[2] == device_id]:
                        self._resident_at.pop(remembered, None)
                for peer in {peer for peer in self.peers if peer.device_id == device_id}:
                    peer.reclaim()
            except Exception as exc:
                return self._exclusive_block(record, [{"type": "peer_unavailable", "detail": str(exc)[:500]}])
            return self._drive_exclusive(record)
        if record["state"] == "expired_draining":
            self.exclusive_store.release(record["lease_id"], now)
            return self.exclusive_store.get(record["request_id"])
        free = world.measured_free.get(device_id) if world.measured_free else None
        if not free or "vram_bytes" not in free:
            return self._exclusive_block(record, [{"type": "memory_unknown"}])
        free_bytes = int(free["vram_bytes"])
        if free_bytes < record["min_free_bytes"]:
            return self._exclusive_block(record, [{
                "type": "external_memory", "free_bytes": free_bytes,
                "min_free_bytes": record["min_free_bytes"],
            }])
        record = self.exclusive_store.mark_exclusive(record["request_id"], record["lease_id"], free_bytes, now)
        with self._exclusive_condition:
            self._exclusive_condition.notify_all()
        return record

    # -- a hold before a restart (restarts.py) --------------------------------
    def set_hold(self, answer: Optional[dict]) -> None:
        with self._exclusive_condition:
            if answer is None and self.hold is not None:
                self._opened = self._now()
            self.hold = answer
            self._exclusive_condition.notify_all()

    def keep_place(self, request_id: str, owner: Optional[str], devices, arrived: float, kind: str = "") -> None:
        with self._exclusive_condition:
            place = self._places.setdefault(request_id, {"owner": owner, "devices": sorted(devices), "kind": kind, "arrived": arrived})
            place["seen"] = self._now()

    def take_place(self, request_id: str, owner: Optional[str], device_id: Optional[str] = None, kind: str = "") -> Optional[float]:
        """When this caller first arrived, if a hold sent it away. One that comes back under a new
        id (`gpu_run` starts its job afresh) is known by its owner and what it asks for."""
        with self._exclusive_condition:
            if request_id not in self._places:
                request_id = next((rid for rid, p in sorted(self._places.items(), key=lambda row: row[1]["arrived"])
                                   if p["owner"] == owner and p["kind"] == kind and (kind or device_id in p["devices"])), None)
            place = self._places.pop(request_id, None)
            return place["arrived"] if place else None

    def drop_place(self, request_id: str) -> None:
        with self._exclusive_condition:
            self._places.pop(request_id, None)
            self._exclusive_condition.notify_all()

    def _place_ahead(self, device_id: str, arrived: float, exclusive_only: bool = False) -> Optional[str]:
        """A caller that arrived earlier, was sent away and has not come back yet."""
        with self._exclusive_condition:
            if self.hold is None:
                now = self._now()
                for rid in [rid for rid, p in self._places.items() if now > max(p["seen"], self._opened) + PLACE_KEPT_S]:
                    del self._places[rid]
            return next((rid for rid, p in self._places.items() if p["arrived"] < arrived and device_id in p["devices"]
                         and not (exclusive_only and p["kind"])), None)

    def places_kept(self) -> dict:
        """For the broker that starts next. Arrivals are this boot's monotonic clock."""
        with self._exclusive_condition:
            return {"boot_id": current_boot_id(), "rows": {rid: dict(p) for rid, p in self._places.items()}}

    def keep_places(self, kept: Mapping) -> None:
        with self._exclusive_condition:
            if kept.get("boot_id") == current_boot_id():
                self._places.update(kept["rows"])
                self._opened = self._now()

    def acquire_exclusive(self, request: Request, device_id: str, min_free_bytes: int,
                          wait_timeout_s=240.0, ttl_s=120.0, queue_wait_s=0.0,
                          caller_gone: Optional[Callable[[], bool]] = None, asks_again: bool = False) -> dict:
        """Take a whole-device lease on ``device_id`` for ``request``.

        ``queue_wait_s`` is how long the caller will wait for ANOTHER request's
        lease on the device to end. Waiters queue in arrival order per device;
        the head begins its own acquisition once the device has no active
        lease, and ``wait_timeout_s`` then bounds draining the device's
        tenants. A holder that stops heartbeating lapses at its TTL and the
        queue moves on, so a dead holder cannot block it forever. With
        ``queue_wait_s == 0`` another request's lease is refused at once.

        ``wait_timeout_s`` bounds a drain that is STUCK (peer unavailable,
        memory unknown, external memory), not one waiting for a tenant to
        finish its work: while every blocker is self-clearing (busy, loading,
        just granted, under its residency floor) the drain deadline rolls
        forward, up to the caller's own window (arrival + ``queue_wait_s``).
        Observed 2026-11-03 on node-a: histo inpainting requests
        with ``yakgrid_wait_s: 3600`` were refused after 240 s with
        "exclusive admission refused: timeout" because the asr tenant on the
        device reported busy, and the client's retries repeated it every ~5 min.

        Observed 2026-11-02 on node-a: two FLUX.2 depth requests sent
        back to back; the second carried ``yakgrid_wait_s: 1800`` and was
        refused immediately with ``other_owner`` because this path never
        queued. Callers describe the job; they must not sequence GPU work.

        ``caller_gone`` (checked about once a second) says the caller hung up.
        Its place in line is given up, a drain it began is failed with
        ``caller_gone``, and a lease granted as it left is released: nobody
        would heartbeat it, and a lease with a long TTL would hold the device
        for nobody (the FLUX profile's is 1800 s).

        While a restart holds new work back (`gate`), a caller in line keeps its place and its
        connection. One that ``asks_again`` is told at once, with the reason and the time, and its
        place is kept. The others are told when this process is about to end.
        """
        if not self.dispatch:
            raise ValueError("exclusive acquisition requires a dispatching host broker")
        if not isinstance(device_id, str) or not device_id:
            raise ValueError("exclusive acquisition requires selector.device_id")
        if (isinstance(queue_wait_s, bool) or not isinstance(queue_wait_s, (int, float))
                or not 0 <= queue_wait_s <= 86400):
            raise ValueError("queue_wait_s must be between 0 and 86400 seconds")
        def refused_for_fault(why):
            # At once, not at the end of the wait: the caller plans again and lands elsewhere.
            return {"granted": False, "exclusive_device": True, "device_id": device_id, "lease_id": None,
                    "request_id": request.id, "state": "failed", "free_bytes": None, "min_free_bytes": min_free_bytes,
                    "blockers": [{"type": "device_fault", "detail": why}], "reason": f"device_fault: {why}"}
        out = self.device_out(device_id)
        if out:
            return refused_for_fault(out)
        world = self.snapshot()
        device = next((d for d in world.devices if d.id == device_id), None)
        if device is None or device.hosted:
            raise ValueError("exclusive acquisition requires a local non-hosted device")
        capacity = (device.capacity or {}).get("vram_bytes")
        if capacity is not None and min_free_bytes > capacity:
            # No release can ever make this fit: waiting would only hold the line.
            return {"granted": False, "exclusive_device": True, "device_id": device_id,
                    "lease_id": None, "request_id": request.id, "state": "failed",
                    "free_bytes": None, "min_free_bytes": min_free_bytes,
                    "blockers": [{"type": "exceeds_capacity", "capacity_bytes": capacity}],
                    "reason": "exceeds_capacity"}
        started = self._now()
        queue_deadline = started + queue_wait_s
        kept = self.take_place(request.id, request.owner, device_id)
        with self._exclusive_condition:
            line = self._exclusive_waiters.setdefault(device_id, [])
            if request.id not in line:
                line.append(request.id)
            arrived = self._exclusive_arrived.setdefault(request.id, started if kept is None else kept)
            if kept is not None:
                line.sort(key=lambda rid: self._exclusive_arrived.get(rid, started))

        def held_back(hold):
            self.keep_place(request.id, request.owner, [device_id], arrived)
            return {**hold, "exclusive_device": True, "device_id": device_id, "lease_id": None,
                    "request_id": request.id, "state": "held", "free_bytes": None, "min_free_bytes": min_free_bytes,
                    "blockers": [{"type": "restart", "restart_id": hold["restart_id"]}]}
        # When this waiter first saw the device without a lease: an older held
        # admission that has been planned since then and still not granted
        # cannot use the device either, and stops holding this one back.
        free_since = None
        try:
            while True:
                out = self.device_out(device_id)
                if out:
                    return refused_for_fault(out)
                hold = self.hold
                if hold and (asks_again or hold.get("leaving") or self._now() >= queue_deadline):
                    return held_back(hold)
                self._lapse_dead_exclusive(device_id)
                with self._exclusive_condition:
                    line = self._exclusive_waiters[device_id]
                    position = line.index(request.id)
                blocker = None
                admission = None
                if position == 0:
                    if self.exclusive_store.active(device_id):
                        free_since = None
                    elif free_since is None:
                        free_since = self._now()
                    admission = (self._older_admission(device_id, arrived, free_since)
                                 or self._place_ahead(device_id, arrived))
                    if admission is None:
                        with self.entry:
                            hold = self.gate()
                            if hold is None:
                                try:
                                    record = self.exclusive_store.begin(
                                        request.id, device_id, request.owner, min_free_bytes,
                                        wait_timeout_s, ttl_s, self._now())
                                    break
                                except RuntimeError:
                                    active = self.exclusive_store.active(device_id)
                                    if active:
                                        blocker = active[0]
                        if hold is not None and (asks_again or self._now() >= queue_deadline):
                            return held_back(hold)
                else:
                    active = self.exclusive_store.active(device_id)
                    blocker = active[0] if active else None
                now = self._now()
                if caller_gone is not None and caller_gone():
                    return {"granted": False, "exclusive_device": True,
                            "device_id": device_id, "lease_id": None,
                            "request_id": request.id, "state": "cancelled",
                            "free_bytes": None, "min_free_bytes": min_free_bytes,
                            "blockers": [], "reason": "caller_gone"}
                if now >= queue_deadline:
                    if blocker is None:
                        # Free device, earlier arrivals still ahead in line.
                        ahead = position + (admission is not None)
                        return {"granted": False, "exclusive_device": True,
                                "device_id": device_id, "lease_id": None,
                                "request_id": request.id, "state": "queued",
                                "free_bytes": None, "min_free_bytes": min_free_bytes,
                                "blockers": [{"type": "queued", "ahead": ahead,
                                              **({"admission": admission} if admission else {})}],
                                "reason": (f"waited {now - started:.0f}s of {queue_wait_s:g}s; "
                                           f"{ahead} earlier request(s) still ahead")}
                    result = self._exclusive_result(
                        blocker, [{"type": "other_owner", "owner": blocker["owner"]}])
                    result.update(
                        granted=False, lease_id=None, state="other_owner",
                        request_id=request.id, min_free_bytes=min_free_bytes,
                        reason=(None if queue_wait_s <= 0 else
                                f"waited {now - started:.0f}s of {queue_wait_s:g}s; device "
                                f"still held by request {blocker['request_id']} "
                                f"({blocker['state']})"))
                    return result
                with self._exclusive_condition:
                    self._exclusive_condition.wait(timeout=min(1.0, queue_deadline - now))
        finally:
            with self._exclusive_condition:
                line = self._exclusive_waiters.get(device_id, [])
                if request.id in line:
                    line.remove(request.id)
                if not line:
                    self._exclusive_waiters.pop(device_id, None)
                self._exclusive_arrived.pop(request.id, None)
                self._exclusive_condition.notify_all()
        self._exclusive_windows[record["request_id"]] = queue_deadline
        try:
            while True:
                record = self._drive_exclusive(record)
                if (caller_gone is not None and record["state"] in ("draining", "exclusive")
                        and caller_gone()):
                    if record["state"] == "exclusive":
                        self.exclusive_release(record["lease_id"])
                        record = self.exclusive_store.get(record["request_id"])
                    else:
                        record = self.exclusive_store.fail(
                            record["request_id"], "caller_gone", self._now())
                        with self._exclusive_condition:
                            self._exclusive_condition.notify_all()
                    return self._exclusive_result(record)
                if record["state"] in {"exclusive", "released", "failed", "timeout"}:
                    return self._exclusive_result(record)
                # The record's deadline, which _drive_exclusive extends while
                # tenants are only finishing work.
                remaining = record["expires_at"] - self._now()
                if remaining <= 0:
                    record = self.exclusive_store.fail(record["request_id"], "timeout", self._now(), "timeout")
                    return self._exclusive_result(record)
                # Re-check before a rolling deadline lapses, so a still-busy
                # tenant extends it rather than the check landing just after.
                with self._exclusive_condition:
                    self._exclusive_condition.wait(timeout=min(1.0, max(remaining / 2, 0.01)))
        finally:
            self._exclusive_windows.pop(record["request_id"], None)

    @staticmethod
    def _serves_on(request: Request, device_id: str, busy_kinds, units) -> bool:
        """``request`` names (or its requirements match) a unit busy on ``device_id``."""
        from .planner import _unit_satisfies
        for kind, busy_device in busy_kinds:
            if busy_device != device_id:
                continue
            if request.kind == kind or (not request.kind and request.requires
                                        and kind in units and _unit_satisfies(units[kind], request.requires)):
                return True
        return False

    def _devices_serving(self, kind: str, requires: Mapping) -> set:
        """Devices with a peer that declares ``kind`` (or a unit satisfying
        ``requires``), as of the last snapshot."""
        from .planner import _unit_satisfies
        out = set()
        for (unit_kind, key), unit in list(self.peer_units.items()):
            if unit_kind == kind if kind else (requires and _unit_satisfies(unit, requires)):
                device_id = self._peer_device.get(key)
                if device_id:
                    out.add(device_id)
        return out

    @contextmanager
    def admission_waiting(self, request: Request, arrived: float):
        """Hold ``request`` (a plain admission hostd keeps for `wait_s`, which
        arrived at ``arrived`` on this broker's clock) in the device arrival
        order for as long as the caller waits."""
        with self._exclusive_condition:
            self._admission_waiters[request.id] = {
                "arrived": arrived, "kind": request.kind,
                "requires": dict(request.requires or {}), "deferred_at": None}
        try:
            yield
        finally:
            with self._exclusive_condition:
                self._admission_waiters.pop(request.id, None)
                self._exclusive_condition.notify_all()

    def admission_deferred(self, request_id: str, attempted_at: float) -> None:
        """A held admission's attempt that began at ``attempted_at`` was not granted."""
        with self._exclusive_condition:
            waiter = self._admission_waiters.get(request_id)
            if waiter is not None:
                waiter["deferred_at"] = attempted_at

    def _older_admission(self, device_id: str, arrived: float,
                         free_since: Optional[float]) -> Optional[str]:
        """A held admission that arrived before ``arrived`` and can be served on
        ``device_id``, which an exclusive acquisition there must let go first.

        One that was planned on the free device (an attempt begun after
        ``free_since``) and still not granted is not waiting for this device:
        a lower-priority request, or one that cannot fit, would otherwise hold
        the exclusive line until its own budget ran out."""
        with self._exclusive_condition:
            waiters = [(w["arrived"], rid, w) for rid, w in self._admission_waiters.items()
                       if w["arrived"] < arrived]
        for _, rid, waiter in sorted(waiters, key=lambda row: row[:2]):
            if (free_since is not None and waiter["deferred_at"] is not None
                    and waiter["deferred_at"] >= free_since):
                continue
            if device_id in self._devices_serving(waiter["kind"], waiter["requires"]):
                return rid
        return None

    def exclusive_ahead(self, request: Request, arrived: float) -> bool:
        """True when every device that can serve the held admission ``request``
        has an exclusive acquisition queued that arrived before it."""
        devices = self._devices_serving(request.kind, request.requires or {})
        with self._exclusive_condition:
            return bool(devices) and all(
                self._place_ahead(device_id, arrived, exclusive_only=True) or any(
                    self._exclusive_arrived.get(rid, arrived) < arrived
                    for rid in self._exclusive_waiters.get(device_id, []))
                for device_id in devices)

    def _lapse_dead_exclusive(self, device_id: str) -> None:
        """Expire leases past their TTL and finish draining expired ones on
        ``device_id``, so a queued waiter is not left to the reconcile cadence."""
        self.exclusive_store.expire(self._now())
        for record in self.exclusive_store.active(device_id):
            if record["state"] == "expired_draining":
                self._drive_exclusive(record)

    def reconcile_exclusive(self) -> None:
        now = self._now()
        self.exclusive_store.expire(now)
        for record in self.exclusive_store.active():
            try:
                self._drive_exclusive(record)
            except Exception as exc:
                self.exclusive_store.blockers(record["request_id"], [{"type": "internal_error", "detail": str(exc)[:500]}], self._now())

    def share_card(self, device_id: str, owner: str, vram_bytes: int, ttl_s: float = 120.0) -> dict:
        """Let ``owner``'s program use ``vram_bytes`` of a card beside whatever is resident.

        Nothing is evicted, drained or waited for: the room is there now or the answer says
        what is in the way. The claim is held in the reservation ledger, so no plan spends it.
        Before this, a 3 GiB browser took an exclusive lease on a whole card, and behind a
        busy model it held that card in `draining` for two minutes and got nothing
        (zz-leaky 2026-12-29: 34 of the last 40 leases ended so)."""
        from .planner import _World
        if not self.dispatch:
            raise ValueError("sharing a card requires a dispatching host broker")
        with self._plan_lock:       # a load planned meanwhile must see the claim, and it the load
            world = self.snapshot()
            device = next((d for d in world.devices if d.id == device_id), None)
            if device is None or device.hosted:
                raise ValueError("sharing requires a local non-hosted device")
            now = self._now()
            why = self._share_refusal(device_id, world.device_leases.get(device_id))
            if why is None:
                shares = self.reservations.shares_on(device_id, now)
                measured = (world.measured_free.get(device_id) or {}).get("vram_bytes")
                if measured is None:
                    why = "card memory is not measured"
                else:
                    # A claim may not show in the reading yet: take the smaller figure.
                    room = min(_World(world).free(device_id).get("vram_bytes", 0.0),
                               measured - sum(s["vram_bytes"] for s in shares))
                    if room < vram_bytes:
                        why = (f"{max(room, 0) / 2**30:.1f} GiB free beside what is on the card, "
                               f"the job needs {vram_bytes / 2**30:.1f}")
            if why is None:
                lease_id = f"shared-lease-{uuid.uuid4().hex}"
                if self._claim_share(lease_id, device_id, owner, vram_bytes, ttl_s):
                    self._log(f"[hostbroker] {owner} shares {device_id}: {vram_bytes / 2**30:.1f} GiB")
                    # A shared claim leaves no lease row: this is how `work_done` finds it after a fault.
                    self._emit(Decision(emitter=self.emitter, emitter_id=self.emitter_id, decision="share",
                                        chosen=device_id, request={"owner": owner, "vram_bytes": vram_bytes}))
                    return {"granted": True, "device_id": device_id, "lease_id": lease_id,
                            "busy": self._busy_on(world, device_id)}
                if self.hold is not None:
                    return {**self.hold, "device_id": device_id, "lease_id": None}
                why = "leased while it was being asked for"
        return {"granted": False, "device_id": device_id, "lease_id": None, "reason": why}

    def _share_refusal(self, device_id: str, lease: Optional[Mapping]) -> Optional[str]:
        if lease:
            return f"leased by {lease.get('owner') or 'another job'} ({lease.get('state')})"
        with self._exclusive_condition:
            if self._exclusive_waiters.get(device_id):
                return "another job is in line for the whole card"
        return None

    def _claim_share(self, lease_id, device_id, owner, vram_bytes, ttl_s, running=False) -> bool:
        """Claim, then look for a lease (see `_drive_exclusive`). ``running``: the program is at
        work already, so a hold on new work is not about it."""
        with self.entry:
            if not running and self.gate() is not None:
                return False
            self.reservations.share(lease_id, device_id, owner, {"vram_bytes": vram_bytes}, self._now() + ttl_s)
        if self.exclusive_store.active(device_id):
            self.reservations.unshare(lease_id)
            return False
        return True

    @staticmethod
    def _busy_on(world, device_id: str) -> list:
        return sorted({p.kind for p in getattr(world, "placements", ()) if p.device_id == device_id and p.busy})

    def share_heartbeat(self, lease_id: str, ttl_s: float = 120.0, claim: Optional[Mapping] = None) -> dict:
        """Renew a shared claim. One this broker does not know (it restarted) is taken up again
        from ``claim``, unless the card has been leased since. ``busy`` names the models working
        on the card as of the last plan, so a timing check can tell whether it had company."""
        now = self._now()
        ok = self.reservations.renew_share(lease_id, now + ttl_s, now)
        if not ok and claim:
            ok = self._claim_share(lease_id, claim["device_id"], claim["owner"], claim["vram_bytes"], ttl_s, running=True)
        device = (self.reservations.shared.get(lease_id) or {}).get("device")
        return {"ok": ok, "busy": self._busy_on(getattr(self, "_last_world", None), device)}

    def share_release(self, lease_id: str) -> bool:
        gone = self.reservations.unshare(lease_id)
        with self._exclusive_condition:
            self._exclusive_condition.notify_all()
        return gone

    def exclusive_heartbeat(self, lease_id: str, ttl_s=120.0) -> bool:
        accepted = self.exclusive_store.heartbeat(lease_id, ttl_s, self._now())
        if accepted:
            with self._exclusive_condition:
                self._exclusive_condition.notify_all()
        return accepted

    def exclusive_release(self, lease_id: str) -> bool:
        accepted = self.exclusive_store.release(lease_id, self._now())
        if accepted:
            with self._exclusive_condition:
                self._exclusive_condition.notify_all()
        return accepted

    def valid_exclusive_owner(self, lease_id: str, owner: str, device_id: str) -> bool:
        lease = self.exclusive_store.get_lease(lease_id)
        return bool(lease and lease["state"] == "exclusive"
                    and lease["owner"] == owner and lease["device_id"] == device_id
                    and lease["expires_at"] > self._now())

    def capacity_advert(self) -> dict:
        """What this host could take, READ-ONLY (fleet placement increment 2): per card its
        capacity, reserve, what placed units hold (an arriving load at its reservation),
        what the ledger holds outside the plan, the foreign tenant, and what is free; the
        host's free RAM; the engines its nodes run; the units resident. From the last
        plan's snapshot (``as_of``), so an advert costs no probe. Nothing places from it
        until the ranker and its refusals exist."""
        from .planner import _World, _device_dims
        if getattr(self, "_last_world", None) is not None and self._world_moves != self.fault_moves and self._plan_lock.acquire(timeout=3.0):
            # A part has gone or come back since that plan: its card must not be missing from this.
            try:
                moves = self.fault_moves
                self._last_world, self._world_moves = self.snapshot(), moves
            finally:
                self._plan_lock.release()
        world = getattr(self, "_last_world", None)
        host_out = self.part_out(f"host:{self.host_id}")
        gone = []
        for d in sorted(self.faults.cards):
            why = self.device_out(d)
            if why:
                back = self.faults.comes_back(f"device:{d}") and self.faults.comes_back(f"host:{self.host_id}")
                size = self._card_sizes.get(d)
                # To a broker that does not know `out`, a card that will be back is one that is taken for now.
                gone.append({"device": d, "host": self.host_id, "out": why, "returns": back, "residents": [], "capacity": size or {},
                             **({"leased": "out of service", "leased_by": why, "measured_free": {"vram_bytes": 0.0}}
                                if back and size else {"leased": None})})
        if world is None:
            return {"host": self.host_id, "as_of": None, "cards": gone, "hosts": {}, "out": host_out,
                    "claimed": self.claimed_hosts()}
        w = _World(world)
        cards = []
        for d in world.devices:
            if not d.hosted:
                self._card_sizes[d.id] = dict(d.capacity)
            if d.hosted or self.device_out(d.id):
                continue
            cards.append({
                "device": d.id, "host": d.host_id,
                "capacity": dict(d.capacity), "reserved": dict(d.reserved),
                "placed": _device_dims(w.used(d.id)), "held": w.held(d.id),
                "foreign": w.foreign(d.id), "free": _device_dims(w.free(d.id)),
                "measured_free": dict((world.measured_free or {}).get(d.id) or {}),
                "residents": sorted({p.kind for p in world.placements if p.device_id == d.id}),
                # Two names for one list while releases with either are in the fleet.
                "busy": self._busy_on(world, d.id),
                "busy_residents": self._busy_on(world, d.id),
                "shared": self.reservations.shares_on(d.id, self._now()),
                "leased": (world.device_leases or {}).get(d.id, {}).get("state"),
                "leased_by": (world.device_leases or {}).get(d.id, {}).get("owner"),
            })
        hold = self.hold
        for card in cards if hold else ():
            # Every release reads this as a card that is taken for now, so jobs plan for another or wait.
            card.update(leased="restarting", leased_by=f"a restart of its broker, about {hold['about_s']} s ({hold['restart_id']})")
        engines = sorted({u.engine for u in world.units.values() if u.engine})
        return {"host": self.host_id, "as_of": world.now, "wall_time": time.time(),
                "fault_rev": self.fault_rev, "cards": cards + gone, "out": host_out, "claimed": self.claimed_hosts(),
                "hosts": {h: dict(v) for h, v in (world.hosts or {}).items()},
                "host_reserve": {h: dict(v) for h, v in (world.host_reserve or {}).items()},
                "engines": engines, "load_s": dict(self.reservations.load_s)}

    commit_wait_s: float = float(os.environ.get("LIVESTACK_COMMIT_WAIT_S", "60"))
    commit_poll_s: float = 1.0

    def _fresh_memory(self, devices) -> Tuple[Dict[str, float], Dict[str, float]]:
        """(device -> free VRAM bytes, host -> available RAM bytes), read now from the
        nodes on ``devices``. A device no node measures is absent: unknown, not free."""
        want = set(devices)
        free: Dict[str, float] = {}
        ram: Dict[str, float] = {}
        for p in list(self.peers):
            try:
                cards = set(getattr(p, "device_candidates", None) or (p.device_id,))
                if not (cards & want) or not hasattr(p, "refresh"):
                    continue
                p.refresh()
                mem = p.device_memory() or {}
                if p.device_id in want and "vram_bytes" in mem:
                    free[p.device_id] = float(mem["vram_bytes"])
                for did, m in (p.candidate_memory() or {}).items():
                    if did in want and (m.get("free") or {}).get("vram_bytes") is not None:
                        free.setdefault(did, float(m["free"]["vram_bytes"]))
                avail = ((p.report() or {}).get("host_mem") or {}).get("available_bytes")
                if isinstance(avail, (int, float)):
                    ram[p.host_id] = float(avail)
            except Exception:
                continue
        return free, ram

    def _commit(self, ld, world: WorldState) -> Optional[str]:
        """None when the load's cards show what it is granted, waiting up to
        `commit_wait_s` for evictions to release; else why not."""
        from .planner import _admission_need, _device_dims
        unit = world.units.get(ld.kind)
        if unit is None or self.commit_wait_s <= 0:
            return None
        ram_need = float((unit.footprint or {}).get("ram_bytes", 0.0) or 0.0)
        host = next((d.host_id for d in world.devices if d.id == ld.device_id), None)
        if ld.devices:
            need = {d: float(_device_dims(ld.shares[d]).get("vram_bytes", 0.0)) for d in ld.devices}
        else:
            need = {ld.device_id: float(_device_dims(_admission_need(unit, 1)).get("vram_bytes", 0.0))}
        deadline = time.monotonic() + self.commit_wait_s
        while True:
            # VRAM always; host RAM only when the unit's figure is a measured RESIDENT
            # peak. A peak that counted swapped bytes (resident + swap) could never be met
            # by MemAvailable, which counts no swap: FLUX depth (55 GiB that way) was
            # refused at every commit on a 62 GB host with 47 GiB available (2026-12-02).
            free, ram = self._fresh_memory(need)
            short = [f"{d} {free[d] / 2**30:.2f} GiB free of {n / 2**30:.2f}"
                     for d, n in need.items() if d in free and free[d] < n]
            # Host RAM too, once the unit's figure is a measured RESIDENT peak (no swap):
            # a peak that counted swapped bytes could never be met by MemAvailable.
            if unit.host_ram_measured and ram_need and host in ram and ram[host] < ram_need:
                short.append(f"host {host} {ram[host] / 2**30:.2f} GiB RAM available of "
                             f"{ram_need / 2**30:.2f} (measured resident peak)")
            if not short:
                return None
            if time.monotonic() >= deadline:
                return "; ".join(short) + f" after {self.commit_wait_s:.0f}s"
            time.sleep(self.commit_poll_s)

    def plan_and_apply(self, requests: Optional[List[Request]] = None,
                       last_evicted_at: Optional[Mapping[str, float]] = None,
                       device_lease_id: Optional[str] = None):
        """Snapshot the fleet, plan, and dispatch every action to the owning peer.
        Evicts are applied before loads so VRAM is freed first. Returns the Plan.

        The snapshot, the plan and the record of its decisions (in-flight loads,
        evictions) happen under `_plan_lock`, so the next plan sees them; the
        calls to the peers happen after it is released."""
        with self._plan_lock:
            moves = self.fault_moves
            world = self.snapshot(requests, last_evicted_at, device_lease_id)
            self._last_world, self._world_moves = world, moves      # what `capacity_advert` reads
            p = plan(world, self.policy)
            requested_ids = {r.id for r in (requests or [])}
            semantic = {r.id: r for r in world.requests if not r.kind}
            self._note_demand([replace(semantic[g.request_id], kind=g.kind)
                               for g in p.of(Grant) if g.request_id in semantic], world.now)
            self._emit_plan(world, p)
            for ev in p.of(Evict):
                if getattr(ev, "caused_by", "") == "footprint_exceeded" and \
                        getattr(self, "reservations", None) is not None:
                    self.reservations.event("footprint_exceeded", ev.device_id, ev.reason,
                                            unit=ev.kind)
            if not self.dispatch:
                # Observe-only. The plan is still computed, recorded and returned —
                # that is the product of a fleet broker — but nothing is sent to a
                # peer. One card, one master: only the host broker on a machine may
                # warm or evict units on that machine.
                self._record_request_grants(p, requested_ids)
                return p
            evicts = [(ev, self._peer_for(ev.kind, ev.device_id, holding=True)) for ev in p.of(Evict)]
            loads = [(ld, self._peer_for(ld.kind, ld.device_id)) for ld in p.of(Load)]
            from .planner import _World, _device_dims
            ledger_view = _World(world)
            stamp = self._clock() if self._clock else 0.0
            for ev, peer in evicts:
                if peer is None:
                    continue
                # The memory stays the ledger's until it is seen to come back.
                for pl in world.placements:
                    if pl.kind == ev.kind and pl.device_id in (ev.devices or (ev.device_id,)):
                        self.reservations.release(pl.kind, pl.device_id,
                                            _device_dims(ledger_view.charge(pl)), stamp)
                # An evicted unit is no longer arriving, whatever we dispatched
                # before. Leaving the entry would reserve the card we just freed.
                # Dropped BEFORE the call, like the warm records its decision
                # first: an evict that raised used to skip this line, so a
                # hung node kept a phantom in-flight placement for the full TTL
                # (llm_general on node-a, 2026-11-01 11:51:48).
                for did in ev.devices or (ev.device_id,):
                    self._in_flight.pop((ev.kind, did), None)
                    self._span_of.pop((ev.kind, did), None)
                # An eviction we ordered is not a blink: drop the stickiness so
                # the card reads free immediately.
                for remembered in [k for k in self._resident_at
                                   if k[1] == ev.kind and k[2] in (ev.devices or (ev.device_id,))]:
                    self._resident_at.pop(remembered, None)
            for ld, peer in loads:
                if peer is None:
                    continue
                # RECORD BEFORE DISPATCHING. What must be remembered is the DECISION
                # to put this unit here, and that is already made — it does not
                # become truer because an HTTP call came back.
                #
                # Recording after the call looked equivalent and was not: `warm` has
                # a 180s timeout and a 27B takes ~5 minutes, so the confirmation
                # cannot arrive for exactly the loads worth remembering. The call
                # raised, this line never ran, and the next cycle — seeing no copy
                # anywhere — warmed a second one on the other card. The dispatch
                # that "failed" had started the load perfectly well.
                for did in ld.devices or (ld.device_id,):
                    self._in_flight[(ld.kind, did)] = (
                        self._clock() if self._clock else 0.0,
                        getattr(peer, "host_id", "") or "")
                    if ld.devices:
                        self._span_of[(ld.kind, did)] = (tuple(ld.devices), dict(ld.shares[did]))
                        # A split worker sizes itself to its grant on each card: that
                        # is what it reserves until it is resident.
                        self.reservations.reserve(ld.kind, did, ld.budgets[did])
        sent = []
        try:
            for ev, peer in evicts:
                if peer is None:
                    continue
                self._log(f"[hostbroker] evict {ev.kind}@{ev.device_id}: {ev.reason}")
                # A raise still aborts the plan (the loads after it were planned
                # into the room this evict was to free); if the unit is in fact
                # still resident, the node's next report says so.
                try:
                    peer.evict(ev.kind)
                except Exception as e:
                    if not (isinstance(e, transport.HTTPError) and e.code == 409):
                        raise
                    return self._evict_refused(p, evicts, loads, sent, ev)
                sent.append(ev)
                self._telemetry.increment(ev.kind, "evicted")
        except BaseException:
            # The loads it aborts were never sent: they must not hold their cards.
            for ld, peer in loads:
                if peer is not None:
                    for did in ld.devices or (ld.device_id,):
                        self._in_flight.pop((ld.kind, did), None)
                        self.reservations.unreserve(ld.kind, did)
            raise
        refused: Dict[str, str] = {}
        for ld, peer in loads:
            if peer is not None:
                self._dispatching.update((ld.kind, d) for d in ld.devices or (ld.device_id,))
        try:
            self._dispatch_loads(loads, world, refused)
        finally:
            for ld, _peer in loads:
                self._dispatching.difference_update((ld.kind, d) for d in ld.devices or (ld.device_id,))
        if refused:
            p = Plan(tuple(
                Defer(request_id=a.request_id,
                      reason=f"load not committed: {refused[a.kind]}; the request may ask again")
                if isinstance(a, Grant) and a.kind in refused else a
                for a in p.actions))
        now = self._now()
        for grant in p.of(Grant):
            if grant.request_id in requested_ids and grant.device_id:
                for did in grant.devices or (grant.device_id,):
                    self._granted_at[(grant.kind, did)] = now
        self._record_request_grants(p, requested_ids)
        return p

    def _evict_refused(self, p, evicts, loads, sent, refused):
        """The node kept ``refused``: a request reached the unit after the snapshot. That
        is an answer, not a fault. Nothing after it happened, so the ledger must not wait
        for its memory (it was reported `eviction_not_released` 120 s later), the loads
        planned into that room are dropped, and their requests wait and are planned again."""
        self._log(f"[hostbroker] evict {refused.kind}@{refused.device_id} refused: "
                  "it took new work first")
        for ev, _peer in evicts:
            if ev not in sent:
                for did in ev.devices or (ev.device_id,):
                    self.reservations.unrelease(ev.kind, did)
        for ld, peer in loads:
            if peer is not None:
                for did in ld.devices or (ld.device_id,):
                    self._in_flight.pop((ld.kind, did), None)
                    self._span_of.pop((ld.kind, did), None)
                    self.reservations.unreserve(ld.kind, did)
        dropped = {ld.kind for ld, _peer in loads}
        return Plan(tuple(
            Defer(request_id=a.request_id,
                  reason=f"{refused.kind} took new work before it could be evicted; "
                         "the request may ask again")
            if isinstance(a, Grant) and a.kind in dropped else a
            for a in p.actions
            if not isinstance(a, Load) and not (isinstance(a, Evict) and a not in sent)))

    def _dispatch_loads(self, loads, world, refused: Dict[str, str]) -> None:
        """Commit and send each load (see `plan_and_apply`); a refused one is named in
        ``refused`` by kind."""
        for ld, peer in loads:
            if peer is None:
                continue
            # COMMIT: the cards must show the bytes this load is granted before it
            # starts (an eviction this plan made may still be releasing them).
            # Refused here, the request is deferred and asks again within its
            # budget -- not told ten minutes into a load that the card was full.
            why = self._commit(ld, world)
            if why:
                for did in ld.devices or (ld.device_id,):
                    self._in_flight.pop((ld.kind, did), None)
                    self._span_of.pop((ld.kind, did), None)
                    self.reservations.unreserve(ld.kind, did)
                self.reservations.event("commit_refused", ld.device_id, f"{ld.kind}: {why}", unit=ld.kind)
                refused[ld.kind] = why
                continue
            self._log(f"[hostbroker] warm {ld.kind}@{ld.device_id}: {ld.reason}")
            try:
                # Tell the node WHICH device the plan chose. A peer that serves
                # one card ignores it; a peer that can see several needs it, or
                # it would pick for itself and the planner's choice would be a
                # suggestion. Older nodes ignore the extra field.
                if ld.devices:
                    # A split load names every card and what it may use on each;
                    # the node starts its worker on exactly those cards.
                    peer.warm(ld.kind, device=ld.device_id,
                              budget=dict(getattr(ld, "budget", {}) or {}),
                              devices=list(ld.devices),
                              budgets={d: dict(b) for d, b in ld.budgets.items()},
                              shares={d: dict(b) for d, b in ld.shares.items()})
                else:
                    peer.warm(ld.kind, device=ld.device_id,
                              budget=dict(getattr(ld, "budget", {}) or {}))
                self._load_ended(ld, True)
            except Exception as e:
                if _definite_failure(e) and e.code >= 500:      # a 4xx is a refusal, not a failed load
                    self._load_ended(ld, False, f"HTTP {e.code}: {e}")
                if getattr(e, "dispatched", True) is False:
                    # The dial died BEFORE the request reached the node (relay
                    # door refused, quota, tunnel down at connect — MeshPeer
                    # marks these `dispatched=False`). Nothing is loading; the
                    # in-flight record written above would reserve the card for
                    # `in_flight_ttl_s` against a warm that never started. Drop
                    # it so a dropped tunnel surfaces as a FAILED warm inside
                    # the warm window, not a stuck in-flight that outlives it.
                    for did in ld.devices or (ld.device_id,):
                        self._in_flight.pop((ld.kind, did), None)
                    self._log(f"[hostbroker] warm {ld.kind}@{ld.device_id} failed "
                              f"before dispatch ({type(e).__name__}: {e}) — load "
                              f"never started, not tracking it in flight")
                elif _definite_failure(e):
                    # The node ANSWERED, and the answer was a failure (an HTTP
                    # 500 from the load, a 409 refusal). Its warm handler is
                    # synchronous, so a response means the load is over — not
                    # running. Keeping the record held the card for the whole
                    # `in_flight_ttl_s` (900 s) against a load that had already
                    # died: node-a 2026-11-01, sdxl_depth_int8 answered
                    # 500 at 12:01:16 and blocked GPU1 until 12:16:04.
                    for did in ld.devices or (ld.device_id,):
                        self._in_flight.pop((ld.kind, did), None)
                    self._log(f"[hostbroker] warm {ld.kind}@{ld.device_id} failed "
                              f"({type(e).__name__}: {e}) — the node answered, the "
                              f"load is over; not tracking it in flight")
                else:
                    # Keep the record. A warm that does not confirm is usually a
                    # warm still running, and assuming otherwise is what duplicates
                    # the model; `in_flight_ttl_s` bounds the wrong guess. Per-load,
                    # so one unresponsive peer cannot abandon the rest of the plan.
                    self._log(f"[hostbroker] warm {ld.kind}@{ld.device_id} did not "
                              f"confirm ({type(e).__name__}: {e}) — treating it as "
                              f"in flight")


    def _load_ended(self, ld, ok: bool, detail: str = "") -> None:
        if self.outcomes is not None:
            for part in (f"service:{ld.device_id}/{ld.kind}", f"device:{ld.device_id}"):
                self.outcomes.add(f"load:{ld.kind}", part, ok, detail)

    # -- distance ------------------------------------------------------------
    def _record_probe_ms(self, key: str, ms: float) -> None:
        """EWMA of one peer's snapshot cost, 0.7 old / 0.3 new.

        This is the cheapest possible distance signal: the probe has to happen
        anyway, so measuring it costs nothing and it is the only latency number
        the fleet has before Phase 2's links matrix. Its limitation is stated
        rather than hidden — it is distance FROM WHERE THIS BROKER SITS, so a
        client in Nanjing must not be ranked by Vaughan's view of Nanjing.
        """
        prev = self.probe_ms.get(key)
        self.probe_ms[key] = ms if prev is None else prev * 0.7 + ms * 0.3

    # -- the fleet view ------------------------------------------------------
    def _capability_of(self, peer, key: str, now: float) -> Optional[dict]:
        """One node's readiness descriptor, cached for `capability_ttl_s`.

        Cached because `/fleet` is a poll surface: without a TTL, a UI ticking at
        1 Hz would probe every node in the fleet every second, and probes to
        Nanjing cost 0.5-1.5 s each. Soft state, like everything else here — a
        cache miss just costs one probe.
        """
        at = self._capability_at.get(key)
        if at is not None and now - at < self.capability_ttl_s:
            return self._capabilities.get(key)
        cap = getattr(peer, "capability", None)
        if cap is None:
            return self._capabilities.get(key)
        # One probe per node at a time; everyone else gets the last known descriptor.
        # 2026-12-03, xc-tower-ubuntu: a slow node's capability asked this broker's /fleet,
        # every /fleet probed that node again, and all 40 worker threads ended up waiting on
        # the same node; admissions and drains waited a minute or more.
        probing = self.__dict__.setdefault("_capability_probing", set())
        with self.__dict__.setdefault("_capability_probing_lock", threading.Lock()):
            if key in probing:
                return self._capabilities.get(key)
            probing.add(key)
        try:
            got = cap()
        except Exception as e:
            self._last_probe_error[key] = str(e)
            self._capability_at[key] = now
            # Keep the LAST known descriptor rather than blanking the row: the
            # row must still say what this node is, and `state`/`last_error`
            # already say that it cannot be read right now.
            return self._capabilities.get(key)
        finally:
            probing.discard(key)
        self._capabilities[key] = got
        self._capability_at[key] = now
        self._capability_observed_at_ms[key] = int(time.time() * 1000)
        return got

    def identity_relations(self, *, max_age_ms: int = 60_000):
        """Current explicit node-to-host assertions and named omission counts."""
        from .identity_facts import valid_identity

        now_ms = int(time.time() * 1000)
        candidates = {}
        counts = {
            "status": "ok",
            "known_peers": len(self.peers),
            "observed": 0,
            "published": 0,
            "missing_stable_identity": 0,
            "missing_benchday_host": 0,
            "stale_observation": 0,
            "conflicting_observation": 0,
        }
        conflicted = set()
        for key, cap in list(self._capabilities.items()):
            if not isinstance(cap, dict):
                continue
            identity_id = cap.get("identity_id")
            host_id = cap.get("benchday_host_id")
            if not valid_identity(identity_id, max_bytes=220):
                counts["missing_stable_identity"] += 1
                continue
            counts["observed"] += 1
            if not valid_identity(host_id, max_bytes=220):
                counts["missing_benchday_host"] += 1
                continue
            observed_at_ms = self._capability_observed_at_ms.get(key)
            if observed_at_ms is None or now_ms - observed_at_ms > max_age_ms:
                counts["stale_observation"] += 1
                continue
            relation = {
                "resource_namespace": "yakgrid:node",
                "resource_id": identity_id,
                "host_id": host_id,
                "observed_at_ms": observed_at_ms,
                "ttl_ms": max_age_ms,
            }
            if identity_id in conflicted:
                continue
            previous = candidates.get(identity_id)
            if previous is not None and previous["host_id"] != host_id:
                candidates.pop(identity_id, None)
                conflicted.add(identity_id)
                counts["conflicting_observation"] += 1
                continue
            if previous is None or observed_at_ms > previous["observed_at_ms"]:
                candidates[identity_id] = relation
        counts["published"] = len(candidates)
        return list(candidates.values()), counts

    def fleet_view(self) -> dict:
        """Every node the broker knows, grouped by host — the whole-fleet view.

        The one rule that shapes it: **an absence is a row, never a gap.** A peer
        that cannot be read this instant still appears, with its state, its age
        and its last error. A view that silently omits what it cannot reach is
        the same failure as a roster that cannot go stale: it can only report
        health, so it cannot report the thing you opened it to find out.

        `probe_ms` is absent until measured, and `load` is absent when the node
        reports none — absent means NO OPINION, and a consumer must never read it
        as idle.
        """
        now = time.time()
        rows_by_host: Dict[str, List[dict]] = {}
        by_key = {peer_key(p): p for p in self.peers}
        if not self.dispatch:
            uncached = observe_capabilities(self, by_key, now)
        # A slow endpoint must not freeze a peer's membership before its
        # residence reading succeeds, or keep a lost node fresh by accident.
        as_of = time.time()
        for row in self.membership_snapshot():
            key = row["peer"]
            peer = by_key.get(key)
            if self.dispatch:
                cap = self._capability_of(peer, key, now) if peer is not None else None
            else:
                cap = observed_capability(self, key, as_of, uncached)
            node = {
                "peer": key,
                "source": row.get("source"),
                "state": row["state"],
                "unseen_seconds": row["unseen_seconds"],
                "device_id": row.get("device_id"),
                # Where the node says it is, carried through from its announce.
                # Reported, never applied here: region is operator policy and
                # the caller enforces it (`client.choose`). Without it on this
                # row the policy has nowhere to read from but a hardcoded host
                # list in every consumer.
                "region": row.get("region"),
                # Who this node is pooled for (from its announce): a grant the
                # admission path enforces. Absent = pooled for everyone.
                "scope": row.get("scope"),
                # The provisioning operation that created this node, if the
                # fleet broker created it. Carried into the view because the
                # view is where a create is CORRELATED with the node it paid
                # for — `fleet_operations` greens an operation only on a node
                # that states this operation's own id and reports ready.
                "operation_id": row.get("operation_id"),
                "kinds": row.get("kinds") or [],
            }
            # Every card a node can start its worker on (a split unit's
            # candidates), so a grant whose primary is any of them resolves here.
            if len(self._peer_candidates.get(key, ())) > 1:
                node["device_candidates"] = list(self._peer_candidates[key])
            if key in self.probe_ms:
                node["probe_ms"] = round(self.probe_ms[key], 1)
            if row.get("last_error"):
                node["last_error"] = row["last_error"]
            if cap:
                node["ready"] = cap.get("ready")
                node["detail"] = cap.get("detail")
                if isinstance(cap.get("device_busy"), str) and cap["device_busy"]:
                    node["device_busy"] = cap["device_busy"]
                if isinstance(cap.get("identity_id"), str):
                    node["identity_id"] = cap["identity_id"]
                if isinstance(cap.get("identity"), dict):
                    node["identity"] = cap["identity"]
                # The node's own statement wins over the announce: a seeded
                # peer never announced at all, and this is the only path that
                # reaches a node on another host.
                if cap.get("region"):
                    node["region"] = cap["region"]
                if cap.get("device_id"):
                    node["device_id"] = cap["device_id"]
                if cap.get("units"):
                    node["kinds"] = node["kinds"] or [cap.get("kind")]
                if cap.get("labels"):
                    node["labels"] = cap["labels"]
                # What the node HAS — a TTS server's voice ids, an ASR's
                # models. Carried so a caller can require one in the request
                # (`/fleet/rank?require=voice:<id>`) rather than resolve a
                # host and then find the voice is on the other one.
                if isinstance(cap.get("inventory"), dict):
                    node["inventory"] = cap["inventory"]
                if isinstance(cap.get("load"), dict):
                    node["load"] = cap["load"]
                    dev = cap["load"].get("device")
                    if isinstance(dev, dict):
                        node["device_mem"] = dev
            # What the last snapshot found on this peer. `resident` is the map
            # the count in `load` cannot give: WHICH units hold the card, and
            # which of them are working right now.
            rep = self.peer_report.get(key) or {}
            resident = rep.get("resident") or {}
            units = [
                {"kind": kind, "priority": u.priority,
                 "residency": int(u.residency),
                 "footprint": dict(u.footprint),
                 "resident": kind in resident,
                 "busy": bool(resident.get(kind)),
                 # Resident, but under a drain: it takes no new work (drains.serving_fence).
                 **({"fenced": True} if kind in (rep.get("fenced") or ()) else {}),
                 # WHAT THIS UNIT IS, carried through from the node's own
                 # `/residence`. Without it the view says a node hosts `llm`
                 # and cannot say that the only thing resident on it is an
                 # embedding model — which is how a ranker hands out a node
                 # that must proxy every LLM request it is sent. Emitted only
                 # when the node published some, so a node that predates
                 # attributes produces a byte-identical row.
                 **({"attributes": dict(u.attributes)} if getattr(u, "attributes", None) else {})}
                for (kind, pk), u in sorted(self.peer_units.items()) if pk == key
            ]
            if units:
                node["units"] = units
            for field in ("process_mem", "host_mem", "leak"):
                if rep.get(field):
                    node[field] = rep[field]
            # How old the two paragraphs above are. The membership row's
            # `unseen_seconds` ages the ROSTER, which an announce refreshes; this
            # ages the SNAPSHOT, which only a successful read of the node can.
            # A consumer that cannot tell them apart shows a wedged node's last
            # residence as current.
            if rep.get("at"):
                node["snapshot_age_s"] = round(max(0.0, now - rep["at"]), 1)
            host = (cap or {}).get("host_id") or row.get("host_id") or "unknown"
            cards = node.get("device_candidates") or [node.get("device_id")]
            faults = [why for d in cards for why in [d and self.device_out(d, loads=False)] if why]
            if faults and len(faults) == len(cards):
                node.update(ready=False, fault=faults[0], detail=faults[0])
            rows_by_host.setdefault(host, []).append(node)
        matrix = self.links_view()
        pol = getattr(self, "fleet_policy", None)
        relays = relays_from_env()
        out = {
            "dispatch": self.dispatch,
            "peers": len(self.peers),
            "generated_at": now,
            # Relay vantages, operator-declared (`LIVESTACK_RELAYS`). A caller
            # with no links row of its own ranks from `relay:<id>` or
            # `region:<r>`; these rows are what those vantages measure from.
            **({"relays": relays} if relays else {}),
            # What is ACTUALLY in force, not what was configured. A quota that
            # failed to parse is a safety control that silently switched off, so
            # the effective value has to be readable rather than inferred from
            # a log line somebody has to think to go and look for.
            # Auth state beside the quota, because a ceiling counted against an
            # owner any caller can choose is decorative, and the two facts are
            # only meaningful together.
            "auth": {"required": getattr(self, "fleet_principals", None) is not None,
                     "principals": sorted(
                         p.name for p in
                         (getattr(self, "fleet_principals", None) or {}).values())},
            "quota": ({"max_concurrent_per_account": pol.max_concurrent_per_account,
                       "account_quotas": dict(pol.account_quotas),
                       "fair_share_penalty_s": pol.fair_share_penalty_s,
                       "usage": self.owner_usage(),
                       # Ceilings and usage per PREFIX, so a reader can see the
                       # aggregate an application answers to without recomputing
                       # it: `attune: 4 (used 3)`. Exact ceilings live in
                       # account_quotas; these are the keys ending in ':'.
                       "prefix_quotas": {k: v for k, v in
                                         pol.account_quotas.items() if k.endswith(":")},
                       "prefix_usage": {k: sum(n for o, n in
                                               self.owner_usage().items()
                                               if o.startswith(k))
                                        for k in pol.account_quotas
                                        if k.endswith(":")}}
                      if pol else None),
            "vantage_host": self.host_id,
            # Only the vantage host's own gate is known here; a peer host's
            # nodes state theirs (`ready` false, `detail` naming the hold).
            "vantage_host_health": self.host_health.read(),
            "device_leases": self.exclusive_store.active(),
            "faults": self.faults_view(),
            "restarts": self.restarts_view(),
            "hosts": {
                h: ({"nodes": sorted(n, key=lambda r: r["peer"])}
                    | ({"links": matrix[h]} if h in matrix else {}))
                for h, n in sorted(rows_by_host.items())
            },
        }
        return out


    restarts: Callable[[], List[dict]] = staticmethod(lambda: [])     # this broker's own open ones; set by hostd

    def restarts_view(self) -> List[dict]:
        """The standing restart requests (restarts.py) of every host, each with a line for people."""
        return [*self.restarts(), *(row for doc in list(self.peer_faults.values()) for row in doc.get("restarts") or []
                                    if isinstance(row, dict) and isinstance(row.get("says"), str))]

    def faults_view(self) -> List[dict]:
        """Every part anybody records as not healthy: this broker's records whole, the others' in short."""
        rows = {r["part"]: r for r in self.faults.view()}
        for host, doc in self.peer_faults.items():
            for part, row in (doc.get("faults") or {}).items():
                if isinstance(row, dict) and part not in rows and row.get("state") != "healthy":
                    rows[part] = {"part": part, "state": row.get("state"), "out": row.get("out"), "reason": None,
                                  "held_back": None, "person": row.get("person"), "said_by": host,
                                  **{k: row.get(k) for k in ("since", "read_at", "next_read_at", "clears")}}
        gate = self.host_health.read()
        if gate["held"]:
            rows.setdefault(f"host:{self.host_id}", {
                "part": f"host:{self.host_id}", "state": "held", "out": f"held in {self.host_health.path}: {gate.get('reason')}",
                "reason": gate.get("reason"), "held_back": None, "person": None})
        return [rows[k] for k in sorted(rows)]

    # -- links (Phase 2: from a star to a matrix) ----------------------------
    def measure_links(self, now: Optional[float] = None, only: Optional[set] = None) -> Dict[str, float]:
        """Time a cheap call to each peer BROKER and learn its own link row.

        `/peers` and not `/status`, deliberately: `/status` refreshes every node
        on the remote host, so a collector polling it would multiply one host's
        probe cost by the number of collectors. `/peers` is roster state the
        broker already holds. The same response carries the remote host's own
        `links`, so one GET buys both the timing and its row of the matrix.

        A link that cannot be measured is left ALONE, not zeroed: no opinion is
        the correct answer for a pair we failed to measure, and a zero would
        read as "adjacent".
        """
        # All at once: each dead host costs its whole timeout, and asked in turn three of them
        # made every other reading 15 s late.
        def one(entry):
            # `url` or `host_id=url`. The explicit form exists because a broker
            # too old to report its own host_id would otherwise key the matrix by
            # URL, and `vantage=host:<id>` could never resolve it — so the
            # operator can name a host before its broker is upgraded, and the
            # remote's own answer wins once it can give one.
            named, base = (entry.split("=", 1) if "=" in entry else (None, entry))
            base = base.rstrip("/")
            started = time.monotonic()
            try:
                return named, base, _http(f"{base}/peers", timeout=5), (time.monotonic() - started) * 1000.0, started
            except Exception as e:
                return named, base, e, None, started

        entries = [e for e in self.link_peers if only is None or e.split("=", 1)[0] in only]
        if not entries:
            return dict(self.link_ms)
        with ThreadPoolExecutor(max_workers=min(16, len(entries))) as pool:
            answers = list(pool.map(one, entries))
        reach = self.__dict__.setdefault("reach", {})
        peer_faults = self.__dict__.setdefault("peer_faults", {})
        asked = self.__dict__.setdefault("_links_asked", {})
        for named, base, doc, ms, started in answers:
            if started < asked.get(base, 0.0):
                continue                # an answer asked for later is already in: this one is old
            asked[base] = started
            if ms is None:
                self._last_probe_error[base] = str(doc)
                reach[named or base] = {"how": _how_unreached(doc, base), "at": time.time(), "error": str(doc)[:160]}
                continue
            hid = doc.get("host_id") or named or base
            prev = self.link_ms.get(hid)
            self.link_ms[hid] = ms if prev is None else prev * 0.7 + ms * 0.3
            links = doc.get("links")
            if isinstance(links, dict):
                self.peer_links[hid] = {k: float(v) for k, v in links.items()
                                        if isinstance(v, (int, float))}
            reach[hid] = {"how": "ok", "at": time.time(), "boot_id": doc.get("boot_id")}
            before = (peer_faults.get(hid) or {}).get("faults")
            peer_faults[hid] = {k: doc[k] for k in ("faults", "reach", "outcomes", "cards", "restarts")
                                if isinstance(doc.get(k), (dict, list, int))}
            if isinstance(doc.get("faults"), dict) and getattr(self, "faults", None) is not None:
                self.faults.adopt(doc["faults"])
                if _outs(before) != _outs(doc["faults"]):
                    self.fault_rev += 1
                    self.replan.set()
        return dict(self.link_ms)

    def links_view(self) -> Dict[str, Dict[str, float]]:
        """The full matrix as this broker knows it: every host's own row, plus
        this broker's row under its own host id. Unmeasured pairs are absent."""
        out = {h: dict(row) for h, row in self.peer_links.items()}
        if self.host_id and self.link_ms:
            out.setdefault(self.host_id, {}).update(
                {k: round(v, 1) for k, v in self.link_ms.items()})
        return out

    # -- the decision ledger -------------------------------------------------
    def _emit(self, decision: Decision) -> None:
        if self.ledger is None:
            return
        self.ledger.append(decision)

    # THE OTHER HOST BROKERS: LIVESTACK_LINK_PEERS plus one fleet list every host shares.
    #
    # Each host's own LIVESTACK_LINK_PEERS went stale as hosts joined: on 2026-12-02
    # xc-tower-ubuntu linked only zz-tower0 and xc-mac-studio, so its fleet views (and a
    # 5.6 h placement dry-run record) never saw zz-whitby or zz-leaky. The fleet list
    # (`LIVESTACK_FLEET_BROKERS_FILE`, default /etc/livestack/fleet-brokers: one
    # `host_id=url` per line, `#` comments) is the same file on every host, re-read when it
    # changes, so a host joins by editing one list and no broker restarts. A broker skips
    # its own line.
    @property
    def link_peers(self) -> List[str]:
        out, seen = [], set()
        for entry in list(getattr(self, "_link_peers", [])) + self._fleet_file_entries():
            named, base = (entry.split("=", 1) if "=" in entry else (None, entry))
            base = base.strip().rstrip("/")
            key = (named or base).strip()
            if not base or key in seen or (named and named.strip() == getattr(self, "host_id", None)):
                continue
            seen.add(key)
            out.append(f"{named.strip()}={base}" if named else base)
        return out

    @link_peers.setter
    def link_peers(self, value: List[str]) -> None:
        self._link_peers = list(value)

    def _fleet_file_entries(self) -> List[str]:
        path = os.environ.get("LIVESTACK_FLEET_BROKERS_FILE", "/etc/livestack/fleet-brokers")
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            return []
        seen = getattr(self, "_fleet_file_seen", (-1.0, []))
        if mtime != seen[0]:
            try:
                with open(path) as fh:
                    lines = [l.split("#", 1)[0].strip() for l in fh]
            except OSError:
                return seen[1]
            seen = self._fleet_file_seen = (mtime, [l for l in lines if l])
        return seen[1]

    def _emit_transition(self, rec, old_state: str, new_state: str) -> None:
        """One `observe` record per membership TRANSITION — never per tick.

        A per-tick emitter is how a 92,089-line log happened, and membership
        already learned that lesson: `fresh->suspect`, `suspect->mia` and
        `mia->fresh` are events, "still gone" is not. Riding the same edge the
        log line rides is what makes that structural rather than remembered.

        Every knob that decided the transition is recorded on the row
        (Phase 8 ledger obligation): the age thresholds, the effective re-probe
        cadence (including an event-driven demotion's fast override), and the
        stable degradation name when the transition is attributable to one.
        """
        if self.ledger is None:
            return
        degradation = self._probe_degradation.get(rec.key)
        policy = self.roster.policy
        self._emit(Decision(
            emitter=self.emitter, emitter_id=self.emitter_id,
            decision="observe",
            candidates=[Candidate(
                id=rec.key, host_id=rec.host_id, device_id=rec.device_id,
                state=new_state,
                distance_ms=self.probe_ms.get(rec.key),
                inputs_at=time.time(),
                outcome="ranked",
                reason=f"membership: {old_state} -> {new_state}",
            )],
            chosen=None,
            request={"membership": {
                # None for an age-based transition; a stable name
                # (mesh_tunnel_down / relay_quota) for an event-driven one.
                "degradation": degradation,
                "suspect_after_s": policy.suspect_after_s,
                "mia_after_s": policy.mia_after_s,
                "probe_every_s": probe_interval(new_state, policy,
                                                override_s=rec.probe_override_s),
            }},
            reason=(f"{rec.key} {old_state} -> {new_state} "
                    f"(unseen {rec.age(self.roster._clock()):.0f}s"
                    + (f", degradation={degradation}" if degradation else "")
                    + (f", last_error={self._last_probe_error[rec.key]}"
                       if self._last_probe_error.get(rec.key) else "")
                    + ")"),
        ))

    def emit_rank(self, result: dict) -> None:
        """One `rank` record per `/fleet/rank` call, with the FULL candidate set.

        Full, including the rows that were filtered out first, because that is
        the field the operator's question turns on: shown a decision, a future
        agent must be able to say "it should have gone to X" — and to check
        itself. If X's row reads `filtered: state=suspect`, the decision was
        right given what was known. If it reads `band<50ms; in_flight=0`, the
        reader can go and ask why load was measured the way it was.
        """
        if self.ledger is None:
            return
        cands = [Candidate(
            id=c.target_id, host_id=c.host_id, device_id=c.device_id,
            state=c.state, ready=c.ready, distance_ms=c.distance_ms,
            distance_band=c.distance_band, load=c.load,
            # The node's own region, so a rejected row reads
            # `filtered: region cn, wanted na` beside the region itself — a
            # retrospective should not have to join the fleet view to learn
            # where the excluded node was.
            region=getattr(c, "region", None),
            inputs_at=c.inputs_at, outcome=c.outcome, rank=c.rank,
            reason=c.reason,
        ) for c in result.get("candidates", [])]
        self._emit(Decision(
            emitter=self.emitter, emitter_id=self.emitter_id,
            kind=result.get("kind"), decision="rank", candidates=cands,
            chosen=result.get("chosen"), reason=result.get("reason"),
            ttl_s=result.get("ttl_s"),
            request={"vantage": result.get("vantage"),
                     "region": result.get("asker_region"),
                     # WHO asked, when they presented a valid credential;
                     # null for an anonymous read. Beside — never instead of —
                     # the owner fields for the same reason as on admit.
                     "principal": result.get("principal"),
                     # The caller's region policy and every row it rejected,
                     # so the ledger record shows the placement the policy
                     # forbade — not just the one it allowed.
                     "region_policy": result.get("region_policy")},
        ))

    def emit_admit(self, result: dict, request: dict, lease_id=None,
                   policy: Optional[dict] = None) -> None:  # noqa: D401
        """One `admit` record per `/fleet/admit`, with the full candidate set and
        the reason each feasible-but-not-chosen target lost.

        Feasible-but-not-chosen is the interesting half. A filtered candidate
        answers "could it have?"; a ranked one answers "should it have?", and
        that is the question the operator actually asked of this system.
        """
        if self.ledger is None:
            return
        granted = bool(result.get("granted"))
        # The id `/fleet/admit` minted before deciding, when it did: the same
        # id names the policy decision, the lease, and the lease's outcome.
        ids = {"decision_id": result["decision_id"]} if result.get("decision_id") else {}
        self._emit(Decision(
            **ids, policy=policy,
            emitter=self.emitter, emitter_id=self.emitter_id,
            kind=result.get("kind"), decision="admit",
            candidates=list(result.get("candidates") or []),
            chosen=(result.get("target") or {}).get("target_id"),
            reason=result.get("reason"),
            # `job_id` is the join key. The admit record, the lease and any
            # provisioning operation raised for this job all name it, so
            # "which machine did that request end up on, and what did it cost"
            # is one query rather than an argument about timestamps.
            request={**request, "job_id": result.get("job_id")},
            dispatched=granted,
            # WHAT HAPPENED, which is the half a log line never has. A grant
            # with no lease is not the same answer as a grant with one: the
            # capacity was promised and never booked, and the next caller will
            # be told the machine is free. Recording the lease id is what lets
            # a reader follow this decision into the lease ledger and out the
            # other side.
            outcome=({"status": "ok" if lease_id else "failed",
                      "recorded_at": time.time(),
                      "served_by": (result.get("target") or {}).get("node"),
                      "lease_id": lease_id}
                     if granted else None),
        ))

    def _emit_plan(self, world: WorldState, p) -> None:
        """One record per Evict/Load/Defer/Grant a plan produced.

        Rate is bounded by the plan, not by the clock: a reconcile tick that
        decides nothing writes nothing. `reason` is the planner's own string —
        those were already good — and what was missing is the CANDIDATE ROWS
        around them. `[hostbroker] evict llm@…: relieve measured over-budget
        pressure` says what happened; it never said what else was possible, so a
        reader could not tell a correct eviction from a wrong one.
        """
        if self.ledger is None:
            return
        actions = list(p.actions)
        if not actions:
            return
        by_device: Dict[str, List[Placement]] = {}
        for pl in world.placements:
            by_device.setdefault(pl.device_id, []).append(pl)
        # What each caller could still wait when this was decided: without it a record
        # cannot say whether a refusal cost anyone anything.
        waits = {r.id: {"wait_budget_s": round(r.wait_budget_s, 1)}
                 for r in world.requests if r.wait_budget_s is not None}
        # The state this plan was made on, stored once and referenced by every
        # action row, so the plan can be re-run (`replay_plan.py`) and not only
        # read. None when no store is wired or the write failed (counted there).
        snapshot = (self.snapshot_store.put(world, self.policy)
                    if self.snapshot_store is not None else None)
        for a in actions:
            device_id = getattr(a, "device_id", None)
            kind = getattr(a, "kind", None)
            decision = {"Evict": "evict", "Load": "load",
                        "Grant": "grant", "Defer": "defer", "Yield": "yield"}[type(a).__name__]
            # What the reader needs beside the reason to audit a PLACEMENT
            # (yakgrid-engine-units design §6): the host-pool arithmetic behind
            # a `ram_bytes` unit, the whole-device claim and the tenants evicted
            # to satisfy it, and which engine (and pinned rev) was loaded. Only
            # what applies is emitted, so a record for anything else is
            # byte-for-byte what it was. NOT named `outcome` — the candidate
            # loop below reuses that name for its `chosen`/`ranked` verdict.
            unit = world.units.get(kind) if kind else None
            placement: dict = {}
            if unit is not None and decision in ("load", "grant", "evict"):
                if getattr(unit, "engine", ""):
                    placement["engine"] = unit.engine
                if getattr(unit, "engine_rev", ""):
                    placement["engine_rev"] = unit.engine_rev
                if getattr(unit, "exclusive_device", False):
                    placement["exclusive_device"] = True
                    evicted_here = sorted({e.kind for e in actions
                                           if isinstance(e, Evict)
                                           and e.device_id == device_id})
                    if evicted_here and decision in ("load", "grant"):
                        placement["evicted"] = evicted_here
            if unit is not None and decision in ("load", "grant"):
                hp = (a.host_pool if isinstance(a, Grant) else None) or None
                if not hp:
                    need = {k: v for k, v in (unit.footprint or {}).items()
                            if k == "ram_bytes"}
                    host_id = next((d.host_id for d in world.devices
                                    if d.id == device_id), "")
                    if need and host_id:
                        hp = {"need": dict(need),
                              "free": dict(world.hosts.get(host_id, {})),
                              "reserve": dict(world.host_reserve.get(host_id, {}))}
                if hp:
                    placement["host_pool"] = dict(hp)
            # Task 8.1's ledger obligation: an eviction that lands on a peer
            # whose current failure is a NAMED transport degradation must say
            # so beside the planner's own (non-transport) cause, so a
            # retrospective can tell "evicted under memory pressure" from
            # "evicted while the tunnel was down". `_peer_device` is soft
            # state from the last successful snapshot — no peer is dialled to
            # build this record.
            transport_degradation = None
            if decision == "evict":
                for peer_key_, did in self._peer_device.items():
                    if did == device_id and self._probe_degradation.get(peer_key_):
                        transport_degradation = self._probe_degradation[peer_key_]
                        break
            cands: List[Candidate] = []
            for other_kind, unit in sorted(world.units.items()):
                resident_here = any(pl.kind == other_kind for pl in
                                    by_device.get(device_id or "", []))
                busy = any(pl.kind == other_kind and pl.busy for pl in
                           by_device.get(device_id or "", []))
                if other_kind == kind:
                    outcome, why = "chosen", (getattr(a, "reason", "") or decision)
                else:
                    outcome = "ranked"
                    why = (f"prio {unit.priority}, tier {int(unit.residency)}, "
                           f"{'resident' if resident_here else 'not resident'}"
                           + (", busy" if busy else ""))
                fp_gb = float((unit.footprint or {}).get("vram_bytes", 0)) / (1 << 30)
                why += f"; footprint {fp_gb:.2f} GiB ({unit.footprint_source})"
                cands.append(Candidate(
                    id=other_kind, device_id=device_id,
                    host_id=next((d.host_id for d in world.devices
                                  if d.id == device_id), None),
                    resident=resident_here, inputs_at=world.now or time.time(),
                    outcome=outcome, reason=why,
                ))
            free = dict(world.measured_free.get(device_id or "", {}) or {})
            self._emit(Decision(
                emitter=self.emitter, emitter_id=self.emitter_id,
                kind=kind, decision=decision, candidates=cands,
                chosen=kind, snapshot=snapshot,
                # An observe-only broker computes plans constantly and dispatches
                # none of them. Without saying so, its records are
                # indistinguishable from a host broker's — and a reader would
                # count evictions that never happened.
                dispatched=self.dispatch,
                reason=("" if self.dispatch else "ADVISORY (observe-only, not dispatched): ")
                       + (getattr(a, "reason", "") or decision)
                       + (f"; measured free {free}" if free else ""),
                outcome=placement or None,
                # Each action kind names what it knows under its OWN name.
                # Grant/Defer/Yield are answerable to a request: `request_id`.
                # Load/Evict are consequences of one: `caused_by`, the owner
                # whose request made the room or brought the unit back
                # ("pressure" for a rule-0 shed). RENAMED 2026-09-20: Grant
                # and Defer used to carry their request id under the key
                # `owner` — a reader digging `request.owner` for an account
                # name found an id instead. No reader of the old key existed
                # in this repository (verified by grep); see
                # `_plans/decision-ledger.md`.
                request=({
                    "request_id": a.request_id,
                    "owner": a.owner,
                    "owner_asserted": a.owner_asserted,
                    **waits.get(a.request_id, {}),
                } if isinstance(a, Grant) else {
                    "request_id": a.request_id,
                    **waits.get(a.request_id, {}),
                } if isinstance(a, (Defer, Yield)) else {
                    "caused_by": getattr(a, "caused_by", None),
                    **({"transport_degradation": transport_degradation}
                       if transport_degradation else {}),
                }),
            ))

    def admit(self, request: Request,
              last_evicted_at: Optional[Mapping[str, float]] = None) -> Optional[str]:
        """Plan for one new lease request; return the granted device id, or None if
        it was deferred (caller retries / time-multiplexes)."""
        p = self.plan_and_apply([request], last_evicted_at)
        for g in p.of(Grant):
            if g.request_id == request.id:
                return g.device_id
        return None


import json as _json

from . import transport


# Statuses that report the ABSENCE of an answer from the node (a proxy or relay
# that gave up waiting), not the node's own answer. A warm that comes back with
# one of these may still be loading.
_NO_ANSWER_STATUSES = frozenset({408, 502, 504})


def _definite_failure(exc: BaseException) -> bool:
    """Did the node itself answer this dispatch with a failure? True for an HTTP
    error response (other than a gateway timeout); False for a timeout, a reset
    or anything else where the node's outcome is unknown."""
    status = getattr(exc, "code", None)
    return (isinstance(exc, transport.HTTPError) and isinstance(status, int)
            and status not in _NO_ANSWER_STATUSES)


def _outs(faults: Optional[Mapping]) -> dict:
    return {p: (r.get("state"), bool(r.get("out"))) for p, r in (faults or {}).items() if isinstance(r, dict)}


def _how_unreached(exc: BaseException, base: str) -> str:
    """`refused`: the machine answered that nothing listens. `hung`: something accepts connections and
    does not answer, or answers nonsense. `unreachable`: not even that. A timeout alone does not say
    which (a dead host's connect and a stuck broker's read both raise it), so the port is tried."""
    import socket
    chain = [e for e in (exc, getattr(exc, "reason", None), exc.__cause__, exc.__context__) if isinstance(e, BaseException)]
    if any(isinstance(e, ConnectionRefusedError) for e in chain):
        return "refused"
    if isinstance(exc, (transport.HTTPError, ValueError)):
        return "hung"
    try:
        target = urllib.parse.urlsplit(base)
        socket.create_connection((target.hostname, target.port or 80), timeout=3).close()
        return "hung"
    except ConnectionRefusedError:
        return "refused"
    except (OSError, ValueError):
        return "unreachable"


def _no_answer_in_time(exc: BaseException) -> bool:
    """A probe that ran out of time, as opposed to one the node refused or
    answered with an error: only this is evidence about the path's speed."""
    reason = getattr(exc, "reason", None)
    return (isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError)
            or "timed out" in str(exc).lower())


def _http(url, body=None, timeout=5, headers=None):
    data = _json.dumps(body).encode() if body is not None else None
    method = "POST" if body is not None else "GET"
    request_headers = {"Content-Type": "application/json"}
    request_headers.update(headers or {})
    target, path = transport.split_target(url)
    _status, _headers, raw = transport.dial(
        target, method, path, headers=request_headers, body=data,
        timeout=timeout)
    return _json.loads(raw.decode()) if raw else {}


_RES_TO_PRIO = {0: 10, 1: 20, 2: 30}


def relays_from_env(env=None) -> Dict[str, dict]:
    """`LIVESTACK_RELAYS`: measured link rows for vantage points that are not
    fleet hosts — a public relay off the tailnet, the hub's edge box::

        {"na-public-a": {"region": "na", "links": {"node-a": 41.0}}}

    The operator states the measurements (the fleet cannot reach a relay that
    is not a livestack host to measure it). A malformed entry is SKIPPED,
    loudly, by the caller — the same discipline as the quota parse: one typo
    must not take every relay with it, and a relay whose links failed to parse
    is a relay whose distances read `unknown`, never a guessed number.
    """
    import os
    raw = ((os.environ if env is None else env).get("LIVESTACK_RELAYS") or "").strip()
    if not raw:
        return {}
    try:
        parsed = _json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("not a JSON object")
    except Exception as e:
        print(f"[yakgrid] LIVESTACK_RELAYS={raw!r} is not a JSON object of "
              f"relay -> {{region, links}} ({e}) — relay vantages answer "
              f"'unknown' until it is fixed", flush=True)
        return {}
    out: Dict[str, dict] = {}
    for rid, spec in parsed.items():
        if not isinstance(spec, dict) or not isinstance(spec.get("links"), dict):
            print(f"[yakgrid] LIVESTACK_RELAYS entry {rid!r} skipped: needs "
                  f"{{'region': ..., 'links': {{host: ms}}}}", flush=True)
            continue
        out[str(rid)] = {
            "region": str(spec.get("region") or "").strip().lower() or None,
            "links": {str(h): float(ms) for h, ms in spec["links"].items()
                      if isinstance(ms, (int, float))},
        }
    return out


# How long after its first lifecycle stamp the broker treats a unit it has never
# seen as loaded before it started (`_stamp_lifecycle`).
LIFE_WARMUP_S = float(os.environ.get("LIVESTACK_LIFE_WARMUP_S", "120"))
# Default `serve_grace_s` for units whose node does not declare one.
SERVE_GRACE_S = float(os.environ.get("LIVESTACK_SERVE_GRACE_S", "60"))
# An in-flight load its owner node reports neither resident nor loading is over,
# once it is this old: long enough for the warm to have reached the node.
IN_FLIGHT_SETTLE_S = float(os.environ.get("LIVESTACK_IN_FLIGHT_SETTLE_S", "15"))


class RestPeer:
    """Peer backed by a livestack node's /livestack REST facade (GET /residence,
    POST /model/warm, POST /model/evict). Priority is derived from the residency
    tier unless overridden. One snapshot per planning cycle."""

    def __init__(self, base_url, priority_for=None, priorities=None, footprints=None,
                 fallback_footprints=None, control_token=None):
        self.base = base_url.rstrip("/")
        self._prio = priority_for or (lambda r: _RES_TO_PRIO.get(r, 100))
        self._priorities = priorities or {}   # explicit kind->priority overrides
        self._footprints = footprints or {}   # explicit kind->vram_bytes overrides
        self._fallback_footprints = fallback_footprints or {}
        self._control_headers = ({"Authorization": f"Bearer {control_token}"}
                                 if control_token else None)
        self._snap = None
        # How long THIS path takes to answer, learned per peer (meshlink
        # ReachClock). A fixed 5 s judged a relayed cross-Pacific path (0.5-3.1 s
        # answers) like a LAN one: its misses marked a healthy node suspect for
        # every caller (2026-12-13). None: the installed meshlink predates it.
        from .meshlink_runtime import reach_clock
        self._reach = reach_clock()

    def _http(self, url, body=None, timeout=5, headers=None):
        """One facade dial. Dispatches through the METHOD (not the module
        function) so a subclass can re-point it: MeshPeer overrides this to
        run the same requests over a meshlink tunnel instead of urllib."""
        return _http(url, body, timeout, headers)

    def refresh(self):
        clock = self._reach
        if clock is None:
            self._snap = self._http(f"{self.base}/residence")
            return self._snap
        started = time.monotonic()
        try:
            self._snap = self._http(f"{self.base}/residence",
                                    timeout=clock.deadline_ms() / 1000.0)
        except Exception as e:
            if _no_answer_in_time(e):
                clock.silent()
            raise
        clock.answered((time.monotonic() - started) * 1000.0)
        return self._snap

    @property
    def leak(self):
        """The node's own report that it holds VRAM its resident units do not
        explain (see meters.leak_signal). None on a healthy node."""
        return (self._s() or {}).get("leak")

    def report(self):
        """What the node says about ITSELF, beyond the units the planner places:
        the process's own VRAM, the host's RAM, and any leak signal.

        The planner has no use for these — it places units, and it already reads
        measured free memory. A person looking at the fleet cannot do without
        them: `device_mem` says how full a card is and never who filled it, and
        nothing at all used to say what a node occupies in host RAM. Read off
        the snapshot the broker already took, so this costs no extra probe."""
        s = self._s() or {}
        out = {k: s[k] for k in ("process_mem", "host_mem", "leak") if s.get(k)}
        held = {u["kind"]: u["host_held_bytes"] for u in s.get("units") or []
                if not u.get("resident") and u.get("host_held_bytes")}
        if held:
            out["loading_host_bytes"] = held      # `_host_pools` charges only the rest
        fenced = [u["kind"] for u in s.get("units") or [] if u.get("fenced") is True]
        if fenced:
            out["fenced"] = fenced
        return out

    def reclaim(self):
        """Ask the node to hand its allocator pool back to the driver.

        The broker cannot do this itself: the memory belongs to the peer's
        process, and only that process can release it. This is the lever that
        was missing when a node reported everything evicted and still held the
        card — detection without it still needs a human.
        """
        # `body={}` is what makes this a POST (see `_http`). It previously
        # passed `method="POST", body={}` as keywords, which `_http` does not
        # accept — so the one lever that recovers a leaked allocator pool raised
        # TypeError every time it was pulled, inside the broker's `except`.
        return self._http(f"{self.base}/model/reclaim", {}, headers=self._control_headers)

    def _s(self):
        return self._snap or self.refresh()

    @property
    def host_id(self):
        return self._s()["host_id"]

    @property
    def device_id(self):
        return self._s()["device_id"]

    @property
    def device_candidates(self):
        """Every device this node can start its worker on, for a split unit;
        its one device when it does not say."""
        s = self._s() or {}
        return tuple(s.get("device_candidates") or (s["device_id"],))

    @property
    def node_id(self):
        """Which PROCESS this is — hostname:port, as the node states it. None on
        a node too old to say, which simply opts out of de-duplication."""
        return (self._s() or {}).get("node_id")

    def units(self):
        snap = self.refresh()
        out = {}
        for u in snap["units"]:
            r = u["residency"]
            # Priority precedence: the operator's explicit broker-side override
            # (`_priorities`) wins; then a priority the NODE declared — it
            # measured what the unit costs, which outranks the tier-derived
            # `_RES_TO_PRIO` guess (a UNPINNED LLM is not always priority 30);
            # then the tier default, exactly as before this existed.
            declared = u.get("priority")
            if u["kind"] in self._priorities:
                prio = self._priorities[u["kind"]]
            elif declared is not None:
                prio = int(declared)
            else:
                prio = self._prio(r)
            reported = u.get("footprint") or {}
            host_dims = {k: v for k, v in reported.items() if k != "vram_bytes"}
            if u["kind"] in self._footprints:
                fp = {"vram_bytes": self._footprints[u["kind"]], **host_dims}
            elif any(float(value) > 0 for value in reported.values()):
                fp = reported
            elif u["kind"] in self._fallback_footprints:
                fp = {"vram_bytes": self._fallback_footprints[u["kind"]], **host_dims}
            else:
                fp = reported
            # Measured peak-activation reserve (absent on nodes that don't report it).
            hdrm = u.get("activation_headroom") or {}
            # THE ENGINE'S OWN REPORT BEATS THE DECLARED NUMBER, now that the
            # planner stops double-counting it (`_World.reserve`). Residence is
            # charged what the card holds (`footprint`, KV pool included);
            # admission needs only the engine's minimum (`min_footprint`: KV
            # for one max-length request), because vLLM sizes its pool to the
            # grant. The activation is inside both, so no separate headroom.
            # A report that did not parse (`measured: unknown`) keeps the
            # declared prior, labelled so. An operator override still wins.
            measured = u.get("measured") or {}
            adm = {}
            if (u["kind"] in self._footprints or measured.get("measured") == "unknown"
                    or not measured.get("footprint") or not measured.get("min_footprint")):
                source = ("declared" if u["kind"] in self._footprints
                          else u.get("footprint_source") or "declared")
            else:
                # The engine's report replaces the DEVICE-dimension number only.
                # Host-scoped dimensions (`ram_bytes`) are carried through from
                # the node's report whatever the device figure says — they are
                # charged to the host pool, not to the card, and dropping them
                # here would place a host-RAM-pinning unit as if it were free.
                fp = {"vram_bytes": float(measured["footprint"]),
                      **{k: v for k, v in reported.items() if k != "vram_bytes"}}
                adm = {"vram_bytes": float(measured["min_footprint"])}
                hdrm = {}
                source = measured.get("source") or "vllm-startup"
            # Declared economics, passed through when set; absent keeps the
            # planner defaults (15 s floor, 1.0 reload) — a node that declares
            # nothing plans exactly as it did before the fields existed.
            out[u["kind"]] = Unit(
                u["kind"], fp, priority=prio,
                residency=Residency(r), activation_headroom=hdrm,
                min_residency_s=(float(u["min_residency_s"])
                                 if u.get("min_residency_s") is not None else 15.0),
                # Shielded this long after it last served (planner `_protected`):
                # the unit's own, else this node's default.
                serve_grace_s=(float(u["serve_grace_s"]) if u.get("serve_grace_s") is not None
                               else SERVE_GRACE_S),
                reload_cost=(float(u["reload_cost"])
                             if u.get("reload_cost") is not None else 1.0),
                # Contention class, when the node declares one.
                # Absent on nodes that do not, which is every
                # node that serves a single model.
                spread_group=u.get("spread_group") or "",
                # What the unit IS, so a requirement can match it.
                attributes=u.get("attributes") or {},
                footprint_source=source,
                admission_footprint=adm,
                # A whole-device claim (an engine that sizes its cache to
                # whatever VRAM is free), and WHICH ENGINE serves the unit —
                # the latter carried for the ledger record only. Absent on
                # nodes that predate the fields: parsed as False/"" and the
                # unit plans exactly as it did.
                exclusive_device=bool(u.get("exclusive_device")),
                engine=str(u.get("engine") or ""),
                engine_rev=str(u.get("engine_rev") or ""),
                keep_warm_s=float(u.get("keep_warm_s") or 0.0),
                # A unit that may be split across this node's cards.
                max_devices=int(u.get("max_devices") or 1),
                per_device_min=dict(u.get("per_device_min") or {}),
                # Measured per card layout (process node `note_measured_hold`).
                footprint_by_cards={int(k): {"vram_bytes": float(v.get("vram_bytes", 0))}
                                    for k, v in (u.get("footprint_by_cards") or {}).items()
                                    if str(k).isdigit() and isinstance(v, dict)
                                    and float(v.get("vram_bytes", 0) or 0) > 0},
                host_ram_measured=u.get("host_ram_source") == "measured-resident")
        return out

    def placements(self):
        snap = self._s()
        out = []
        for u in snap["units"]:
            if not u["resident"]:
                continue
            devices = tuple(u.get("devices") or ())
            # Requests waiting for it at the node: it serves them before the card
            # switches (planner `_protected`, batched swaps).
            q = u.get("queue") or {}
            running = int(q.get("in_flight") or 0)
            queued = int(q.get("waiting") or 0) + running
            # Older residence reports only put consumer leases in "busy".
            # Preserve demand, but also protect the actual serving slots
            # after the planner's batch window has elapsed.
            busy = bool(u["busy"] or running > 0)
            if len(devices) > 1:
                # A split copy: one row per card, each charged its own share.
                for did in devices:
                    out.append(Placement(u["kind"], did, busy=busy, span=devices,
                                         can_yield=u.get("can_yield") is True,
                                         share=dict((u.get("shares") or {}).get(did) or {}),
                                         queued=queued))
            else:
                out.append(Placement(u["kind"], snap["device_id"], busy=busy,
                                     can_yield=u.get("can_yield") is True,
                                     queued=queued))
        return out

    def authoritative_absent(self):
        """Units this node says are NOT resident, when it is the authority on it.

        `residence_authority: owner` means the report comes from the process that
        starts and stops the worker (the process-node facade), not from a health
        probe against a model server that may merely be busy. Its "absent" is a
        fact, so the broker must not keep believing the unit resident for
        `residency_grace_s` (see `_with_recently_resident`). Empty for every node
        that does not say so: their absence stays a sample."""
        snap = self._s() or {}
        # A unit whose node reports it `stopped` (no engine process at all, e.g.
        # yakgrid-llm after its own idle sweep) is absent whoever the authority.
        stopped = frozenset(u["kind"] for u in snap.get("units", [])
                            if u.get("stopped") and not u.get("resident"))
        if snap.get("residence_authority") != "owner":
            return stopped
        return frozenset(u["kind"] for u in snap.get("units", []) if not u.get("resident"))

    def loading_units(self):
        """{kind: devices} of loads the node that owns the worker says are running."""
        snap = self._s() or {}
        if snap.get("residence_authority") != "owner":
            return {}
        return {u["kind"]: list(u.get("devices") or ()) for u in snap.get("units", [])
                if u.get("loading") is True and not u.get("resident")}

    def settled_absent(self):
        """Units the node that owns the worker says are neither resident nor loading.

        Only a node that reports `loading` per unit (the process-node facade) can
        say so; for every other node it is empty, and an in-flight load stays
        believed until it arrives or its TTL ends."""
        snap = self._s() or {}
        if snap.get("residence_authority") != "owner":
            return frozenset()
        return frozenset(u["kind"] for u in snap.get("units", [])
                         if not u.get("resident") and u.get("loading") is False)

    def device_memory(self):
        """Measured free resource vector (e.g. {"vram_bytes": ...}) the node read off
        its device this snapshot, or None if the node reports no live meter."""
        dev = self._s().get("device_mem")
        if not dev or not dev.get("free"):
            return None
        return dict(dev["free"])

    def device_capacity(self):
        """Measured device capacity (real total / recommended working set), or None."""
        dev = self._s().get("device_mem")
        if not dev or not dev.get("capacity"):
            return None
        return dict(dev["capacity"])

    def candidate_memory(self):
        """`{device_id: {"capacity": {...}, "free": {...}}}` for every card the
        node can start its worker on, or {} when it reports none."""
        return dict((self._s() or {}).get("candidate_mem") or {})

    def capability(self):
        """The node's readiness descriptor, UNCACHED.

        Deliberately not folded into the `_snap` cache that `/residence` uses:
        `/capability` is the surface carrying `ready`, `detail` and `load`, and
        load computed at read time is the entire contract (see facade.py). A
        cached load report would say an engine is idle while it is saturated,
        which is worse than saying nothing. The caching that `/fleet` needs is
        a TTL at the BROKER, where the poll rate is known.
        """
        return self._http(f"{self.base}/capability")

    def warm(self, kind, device=None, budget=None, devices=None, budgets=None, shares=None):
        body = {"unit": kind}
        if device:
            body["device"] = device
        if budget:
            body["budget"] = dict(budget)
        if devices:
            body["devices"] = list(devices)
            body["budgets"] = {d: dict(b) for d, b in (budgets or {}).items()}
            body["shares"] = {d: dict(b) for d, b in (shares or {}).items()}
        self._http(f"{self.base}/model/warm", body, timeout=180,
                   headers=self._control_headers)

    def evict(self, kind):
        self._http(f"{self.base}/model/evict", {"unit": kind}, timeout=60,
                   headers=self._control_headers)
