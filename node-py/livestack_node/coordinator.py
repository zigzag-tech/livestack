"""LivestackCoordinator — the lease-driven implementation of the Coordinator seam.

polycore defines the ``Coordinator`` seam and ships a ``LocalCoordinator`` (today's
COLOAD + evict-all-on-idle). This is the livestack implementation: residence is
**lease-driven** — a unit stays resident while it holds an active lease (an explicit
broker lease from a consumer, or a usage lease refreshed on each use) or is
``HARD_PIN``. Idle eviction is per-unit; pinned units are kept (and, on an exclusive
one-model server, restored when the GPU slot frees).

Dependency direction: livestack imports polycore (for ``ResidencyPolicy``); polycore
never imports livestack. All Coordinator methods run on the GPU executor thread with
the manager's ``_guard`` held by the caller, so driving ``manager._load``/``_evict``
here is safe. ``note_usage``/broker bookkeeping touch no device state.
"""
from __future__ import annotations

import time
from typing import Callable, Dict, Optional, Protocol, runtime_checkable

from .lease import Capability, CapabilityLeaseStore, Requirement
from .manager import ResidencyPolicy

class ActiveConsumerLeaseError(RuntimeError):
    """An accepted consumer still owns this unit; eviction must defer."""


class ActiveUnitRequestError(RuntimeError):
    """An engine request still occupies a slot on this unit."""


_HARD_PIN = ResidencyPolicy.HARD_PIN

# Usage leases with a non-positive TTL never expire (mirrors idle_seconds<=0).
_FOREVER = 100 * 365 * 24 * 3600.0


@runtime_checkable
class Coordinator(Protocol):
    """Policy seam for residency (formerly ``polycore.Coordinator``). Methods run on
    the GPU executor thread, with the manager's ``_guard`` held by the caller.
    Implementations drive the manager's ``_load``/``_evict`` primitives; they never
    touch the device directly."""

    def bind(self, manager) -> None:
        """Attach the local executor (ModelManager) this coordinator drives."""

    def acquire(self, name: str, device: "Optional[str]" = None,
                budget: "Optional[dict]" = None) -> object:
        """Make ``name`` resident and return its model, evicting per policy.

        ``device`` is the planner's placement, passed through to the loader."""

    def idle_sweep(self) -> bool:
        """Evict per policy if idle past the timeout. Return whether anything was
        evicted."""

    def on_release_all(self, evicted: list) -> None:
        """Hook after ``unload_now`` force-evicts everything (e.g. notify the broker)."""

    def on_evict_request(self, name: str) -> None:
        """Broker → 'please unload ``name``'. Local executor obliges. No-op locally."""

    def report_busy(self, name: str, busy: bool) -> None:
        """Surface a busy/idle edge for ``name`` (e.g. to the broker). No-op locally."""

    def on_degraded(self, name: str) -> None:
        """A resident unit failed its FUNCTIONAL health probe and was just
        evicted+reloaded locally. Heartbeat/busy-idle liveness can't see this
        (the process never died), so surface it to the broker for fleet health /
        reload accounting. No-op locally — the manager already did the reload."""


class LocalCoordinator:
    """The in-process residency discipline (formerly ``polycore.LocalCoordinator``).

    ``coload=True``  : acquiring a unit does NOT evict the others (several resident).
    ``coload=False`` : acquiring one evicts any other (one-in-VRAM behaviour).
    Idle sweep evicts ALL resident units once idle past the timeout.
    """

    def __init__(self, coload: bool = True):
        self.coload = coload
        self.mgr = None

    def bind(self, manager) -> None:
        self.mgr = manager

    def acquire(self, name: str, device: "Optional[str]" = None,
                budget: "Optional[dict]" = None) -> object:
        m = self.mgr
        # The planner decides eviction (COLOAD vs one-in-VRAM); we execute it.
        evict, load = m._planner.plan_acquire(self.coload, name)
        for other in evict:
            m._evict(other)
        model = None
        for n in load:
            # Only the REQUESTED unit takes the assignment; a co-loaded warm-floor
            # unit is not what the planner placed this cycle.
            model = m._load(n, device if n == name else None,
                            budget if n == name else None)
        return model if load else m.units[name].model

    def idle_sweep(self) -> bool:
        m = self.mgr
        idle_for = time.monotonic() - m.last_used
        victims = m._planner.plan_idle_sweep(m.idle_seconds, idle_for)
        for name in victims:
            m._evict(name)
        return bool(victims)

    # Local mode has no broker; these are no-ops.
    def on_release_all(self, evicted: list) -> None:
        return None

    def on_evict_request(self, name: str) -> None:
        if self.mgr and self.mgr._planner.is_resident(name):
            self.mgr._evict(name)

    def report_busy(self, name: str, busy: bool) -> None:
        return None

    def on_degraded(self, name: str) -> None:
        return None


class LivestackCoordinator:
    """Implements ``polycore.Coordinator``.

    coload=True  : acquiring a unit leaves co-resident units alone (polyasr).
    coload=False : acquiring one evicts any other — one-in-VRAM (polytts).
    usage_ttl_seconds: a unit stays resident this long after its last use (the
        idle-evict knob). <=0 => used units never idle-evict.
    """

    def __init__(self, host_id: str, coload: bool = True, usage_ttl_seconds: int = 0,
                 broker: Optional[CapabilityLeaseStore] = None,
                 clock: Optional[Callable[[], float]] = None):
        self.host_id = host_id
        self.coload = coload
        self._usage_ttl = usage_ttl_seconds
        self._clock: Callable[[], float] = clock or time.monotonic
        # The broker tracks explicit consumer leases AND implicit usage leases;
        # in the single-node case it is in-process, but the same store federates.
        self.broker = broker or CapabilityLeaseStore(clock=self._clock)
        self.mgr = None
        self._usage_lease: Dict[str, str] = {}

    # --- polycore.Coordinator seam -----------------------------------------
    def bind(self, manager) -> None:
        self.mgr = manager
        for name, unit in manager.units.items():
            self.broker.register(Capability(
                kind=name, host_id=self.host_id, slots=64,
                lease_ttl_seconds=(self._usage_ttl or None),
            ))

    def acquire(self, name: str, device: "Optional[str]" = None,
                budget: "Optional[dict]" = None):
        m = self.mgr
        # EXCLUSIVE OVERRIDES COLOAD (harmony-engine-units). A unit declaring
        # `exclusive_device` claims the DEVICE, not a slot beside its siblings —
        # an engine that sizes its cache to the free VRAM will not start into a
        # busy card at all (measured: Strata saw 399 MiB free and its
        # cudaMalloc failed). coload says "siblings may stay"; it cannot make
        # room the exclusive unit's own declaration says must be empty. This is
        # also what keeps the "broker temporarily forgot" fallback safe: that
        # path loads WITHOUT the planner, and the only room-making left is here.
        unit = m.units.get(name)
        exclusive = getattr(unit, "exclusive_device", False)
        for other in list(m._resident):
            if other == name:
                continue
            # ...and the claim is symmetric: nothing co-places WITH an
            # exclusive resident either. Acquiring a plain unit beside one
            # produced two tenants the planner models as impossible — the world
            # then read the card massively over-budget and step 0 shed in a
            # loop (ledger: "relieve measured over-budget pressure" every ~10 s,
            # 2026-10-02). The exclusive tenant leaves first, whatever coload
            # says.
            other_unit = m.units.get(other)
            if (not self.coload or exclusive
                    or getattr(other_unit, "exclusive_device", False)):
                # ...but NEVER out from under in-flight work. The planner's
                # rule is "a busy one defers the admission" (idle-only
                # preemption); a local acquire that kills a busy engine
                # mid-generation turns a live stream into a broken one
                # (measured 2026-10-02: title traffic bouncing the models cut
                # a 26k-token generation with ReadError). Refuse instead — the
                # caller retries, the stream survives. Exclusive or not, the
                # busy tenant is the one thing this cannot take.
                if getattr(other_unit, "busy", False) or self._has_consumer_lease(other):
                    raise RuntimeError(
                        f"{other} is busy with in-flight work; refusing to "
                        f"interrupt it to load {name} (retry once it is idle)")
                m._evict(other)
        if name not in m._resident:
            m._load(name, device, budget)
        self._note_usage(name)
        return m.units[name].model

    def idle_sweep(self) -> bool:
        m = self.mgr
        self.broker.reap_expired()
        active = self.broker.active_kinds()
        changed = False
        for name in list(m._resident):
            if self._pinned(name) or name in active or getattr(m.units[name], "busy", False):
                continue
            m._evict(name)
            self._drop_usage(name)
            changed = True
        # Keep pinned units warm: always under coload; on an exclusive server only
        # when the slot is free (never thrash an actively-leased other engine).
        pinned = [n for n, u in m.units.items() if self._pinned(n)]
        if self.coload:
            for n in pinned:
                if n not in m._resident:
                    m._load(n); changed = True
        elif pinned and not m._resident:
            m._load(pinned[0]); changed = True
        return changed

    def on_release_all(self, evicted: list) -> None:
        for name in evicted:
            self._drop_usage(name)

    def _has_consumer_lease(self, name: str) -> bool:
        now = self._clock()
        return any(lease.capability_kind == name and lease.expires_at > now
                   and not lease.owner_id.startswith("__usage__")
                   for lease in self.broker.list_leases())

    def on_evict_request(self, name: str) -> None:
        # The manager guard is held on the GPU executor. Lease admission uses
        # that SAME guard, so a stale broker plan cannot pass the check and
        # evict after a new consumer has acquired ownership.
        if self._has_consumer_lease(name):
            raise ActiveConsumerLeaseError(f"unit '{name}' has an active consumer lease")
        m = self.mgr
        if name in m._resident and not self._pinned(name):
            # A plan can be older than a request. Recheck the occupied
            # slots under the same eviction guard before freeing the unit.
            if getattr(m.units[name], "busy", False):
                raise ActiveUnitRequestError(f"unit '{name}' has an in-flight request")
            m._evict(name)
            self._drop_usage(name)

    def report_busy(self, name: str, busy: bool) -> None:
        if busy:
            self._note_usage(name)

    # --- explicit consumer leases (driven by the REST facade / broker) ------
    def acquire_lease(self, kind: str, owner_id: str,
                      ttl_seconds: Optional[int] = None):
        with self.mgr._guard:
            return self.broker.acquire_lease(Requirement(kind=kind), owner_id=owner_id,
                                             ttl_seconds=ttl_seconds)

    def heartbeat_lease(self, lease_id: str, ttl_seconds: Optional[int] = None):
        with self.mgr._guard:
            return self.broker.heartbeat_lease(lease_id, ttl_seconds=ttl_seconds)

    def release_lease(self, lease_id: str) -> bool:
        with self.mgr._guard:
            return self.broker.release_lease(lease_id)

    def status(self) -> dict:
        now = self._clock()
        self.broker.reap_expired(now)
        return {
            "host_id": self.host_id,
            "coload": self.coload,
            "usage_ttl_seconds": self._usage_ttl,
            "resident": sorted(self.mgr._resident) if self.mgr else [],
            "pinned": sorted(n for n in (self.mgr.units if self.mgr else [])
                             if self._pinned(n)),
            "active_leases": [
                {"lease_id": l.lease_id, "kind": l.capability_kind, "owner_id": l.owner_id}
                for l in self.broker.list_leases()
            ],
        }

    # --- internals ----------------------------------------------------------
    def _pinned(self, name: str) -> bool:
        unit = self.mgr.units.get(name)
        return unit is not None and unit.residency_policy == _HARD_PIN

    def _note_usage(self, name: str) -> None:
        ttl = self._usage_ttl if self._usage_ttl > 0 else _FOREVER
        existing = self._usage_lease.get(name)
        if existing is not None and self.broker.heartbeat_lease(existing, ttl_seconds=ttl):
            return
        lease = self.broker.acquire_lease(Requirement(kind=name),
                                          owner_id=f"__usage__:{name}", ttl_seconds=ttl)
        if lease is not None:
            self._usage_lease[name] = lease.lease_id

    def _drop_usage(self, name: str) -> None:
        lid = self._usage_lease.pop(name, None)
        if lid is not None:
            self.broker.release_lease(lid)
