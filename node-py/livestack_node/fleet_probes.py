"""I/O for one observe-only broker snapshot.

The caller is the only writer of broker state. Independent reads advance
membership in completion order. Placement accounting retains roster order.
"""
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Optional


MAX_FLEET_READS = 6


@dataclass(frozen=True)
class Observation:
    units: dict
    placements: list
    elapsed_ms: float


@dataclass(frozen=True)
class FailedProbe:
    detail: str
    degradation: Optional[str]


def _probe(peer):
    started = time.monotonic()
    try:
        units = peer.units()
        placements = peer.placements()
    except Exception as exc:
        return FailedProbe(str(exc), getattr(exc, "degradation", None))
    return Observation(units, placements, (time.monotonic() - started) * 1000)


def observations(due, record, *, dispatch):
    """Measure only the eligible peers, once each, under their own timeouts.

    Host brokers can dispatch work. Preserve their original interleaving
    between each probe and its accounting, without creating a worker pool.
    """
    if dispatch:
        for key, peer, registration in due:
            value = _probe(peer)
            record(key, value, registration)
            yield key, peer, registration, value
        return

    readings = {}
    # Assign each index before submitting. A slow first peer should neither
    # delay health evidence for others nor lose its canonical priority.
    ordered = []

    def scheduled():
        for item in due:
            ordered.append(item)
            yield item

    for (key, _, registration), result in _completed(scheduled(), _probe):
        if record(key, result, registration):
            readings[key] = result
    for key, peer, registration in ordered:
        if key in readings:
            yield key, peer, registration, readings[key]


def _completed(due, read):
    # No eager map: both running and submitted reads count against the cap.
    slots = iter(due)
    pending = {}
    with ThreadPoolExecutor(max_workers=MAX_FLEET_READS, thread_name_prefix="fleet-read") as pool:
        while True:
            while len(pending) < MAX_FLEET_READS:
                item = next(slots, None)
                if item is None:
                    break
                key, peer, registration = item
                pending[pool.submit(read, peer)] = item
            if not pending:
                break
            finished, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in finished:
                yield pending.pop(future), future.result()


def _descriptor(peer):
    try:
        value = peer.capability()
    except Exception as exc:
        return FailedProbe(str(exc), getattr(exc, "degradation", None))
    if not isinstance(value, dict):
        return FailedProbe("invalid capability response", None)
    return value


def _due(broker, key, now):
    last = broker._capability_at.get(key)
    return last is None or now - last >= broker.capability_ttl_s


def _refresh_due(broker, key, now, active):
    """Schedule a positive, measured peer before the hard read deadline.

    An overlapping fleet read cannot wait on a descriptor (it can itself
    be called by one). Let it see the remaining *original* lifetime while
    a renewal is running. Failed or negative replies wait the full TTL.
    """
    ttl = broker.capability_ttl_s
    if ttl > 0 and key in active and broker._capabilities.get(key, {}).get("ready") is True:
        return _due(broker, key, now + min(5.0, ttl / 3))
    return _due(broker, key, now)


def observe_capabilities(broker, peers, now):
    """Only one poll drives I/O. A capability can itself call the fleet,
    so waiting on the owner of the refresh would deadlock that server.
    Concurrent readers take completed, unexpired observations only.
    """
    uncached = {}
    if not broker._view_refresh_lock.acquire(blocking=False):
        return uncached
    try:
        def due():
            registrations = dict(broker.roster._records)
            # When descriptors expire together, a window of missing
            # endpoints must not block every proven, current server.
            active = {key for key in peers
                      if key in broker.probe_ms and broker.roster.state_of(key) == "fresh"}
            for key in sorted(peers, key=lambda k: k not in active):
                peer = peers[key]
                registration = registrations.get(key)
                if (registration is not None and broker.roster._records.get(key) is registration
                        and callable(getattr(peer, 'capability', None))
                        and _refresh_due(broker, key, now, active)):
                    yield key, peer, registration

        for (key, _, registration), value in _completed(due(), _descriptor):
            if broker.roster._records.get(key) is not registration:
                continue
            at = time.time()
            if isinstance(value, FailedProbe):
                broker._last_probe_error[key] = value.detail
                broker._capabilities[key] = {"ready": False, "detail": "capability_failed"}
                broker._capability_observed_at_ms.pop(key, None)
            else:
                broker._capabilities[key] = value
                broker._capability_observed_at_ms[key] = int(at * 1000)
            broker._capability_at[key] = at
            if broker.capability_ttl_s <= 0:
                uncached[key] = registration, broker._capabilities[key]
        return uncached
    finally:
        broker._view_refresh_lock.release()


def observed_capability(broker, key, now, uncached):
    if key in uncached:
        registration, value = uncached[key]
        if broker.roster._records.get(key) is registration:
            return value
    if _due(broker, key, now):
        return {"ready": False, "detail": "capability_pending"}
    return broker._capabilities.get(key, {"ready": False, "detail": "capability_unavailable"})
