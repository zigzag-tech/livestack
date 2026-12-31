"""I/O for one observe-only broker snapshot.

The caller is the only writer of broker state. Independent reads advance
membership in completion order. Placement accounting retains roster order.
"""
import logging
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from heapq import heappop, heappush
from threading import Condition
from typing import Optional


MAX_FLEET_READS = 6
VIEW_WAIT_S = 4.0
log = logging.getLogger(__name__)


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


def _renewable(cap):
    if cap.get("ready") is True:
        return True
    # A language facade with no engine yet can be a real cold choice. Renew
    # its evidence, never its permission to serve. Do not generalize this to
    # other not-ready replies (including a foreign listener or failed probe).
    units = cap.get("units")
    return (cap.get("kind") == "llm" and cap.get("ready") is False
            and cap.get("detail") == "no unit resident" and cap.get("resident") == []
            and not cap.get("device_busy") and isinstance(units, list) and bool(units)
            and all(isinstance(unit, str) and unit for unit in units))


def _due(broker, key, now):
    last = broker._capability_at.get(key)
    return last is None or now - last >= broker.capability_ttl_s


class _ViewDemand:
    """One wakeup for descriptor completions and newly arriving readers."""

    def __init__(self):
        self.scan = None
        self.changed = Condition()
        self.requested_at = 0.0

    def requested(self, now):
        with self.changed:
            self.requested_at = max(self.requested_at, now)
            self.changed.notify()

    def completed(self, future):
        with self.changed:
            self.changed.notify()

    def wait(self, pending, requested_at, timeout):
        # Check inside the lock. An arrival between scheduling and waiting
        # cannot be lost. No lock is held while reading a descriptor.
        with self.changed:
            self.changed.wait_for(
                lambda: self.requested_at > requested_at or any(f.done() for f in pending),
                timeout=timeout)
        return [f for f in pending if f.done()]


def _read_capabilities(broker, peers, registrations, started, demand):
    """One bounded owner, including renewals on behalf of later readers.

    Only original reads keep the scan alive. No wait solely for a future
    deadline, no retry of a failed descriptor and no duplicate in flight.
    """
    active, ordinary, deadlines = deque(), deque(), []
    ttl = broker.capability_ttl_s
    lead = min(5.0, ttl / 3)
    order = {key: i for i, key in enumerate(peers)}

    def measured(key):
        return key in broker.probe_ms and broker.roster.state_of(key) == "fresh"

    def schedule(item, repeat):
        key = item[0]
        observed = broker._capability_at.get(key)
        if (observed is not None and ttl > 0 and measured(key)
                and _renewable(broker._capabilities.get(key, {}))):
            heappush(deadlines, (observed + ttl - lead, order[key], item, repeat, observed))

    for key, peer in peers.items():
        registration = registrations.get(key)
        if registration is None or not callable(getattr(peer, "capability", None)):
            continue
        item = key, peer, registration
        if not _due(broker, key, started):
            schedule(item, False)
        elif measured(key):
            active.append((item, False))
        else:
            ordinary.append(item)

    pending, slow_pending, originals = {}, set(), set()
    with ThreadPoolExecutor(max_workers=MAX_FLEET_READS, thread_name_prefix="fleet-read") as pool:
        while True:
            now, requested = time.time(), demand.requested_at
            while deadlines and deadlines[0][0] <= now:
                _, _, item, repeat, observed = deadlines[0]
                # Deadlines are in observation order. Keep this one parked
                # for the first later reader, even if its window has opened.
                if repeat and requested <= observed:
                    break
                heappop(deadlines)
                key = item[0]
                if repeat and not (ordinary or originals):
                    continue
                if measured(key):
                    active.append((item, repeat))
                elif not repeat and _due(broker, key, now):
                    ordinary.append(item)
            # Leave a slot for an imminent renewal. Still let one ordinary
            # read progress even when live descriptors keep coming due.
            reserve = bool(deadlines and deadlines[0][0] - now <= lead)
            while len(pending) < MAX_FLEET_READS:
                if active and (not ordinary or slow_pending or len(pending) < MAX_FLEET_READS - 1):
                    (item, repeat), slow = active.popleft(), False
                elif ordinary and (active or not reserve or len(pending) < MAX_FLEET_READS - 1):
                    item, repeat, slow = ordinary.popleft(), False, True
                else:
                    break
                key, peer, registration = item
                if broker.roster._records.get(key) is not registration:
                    continue
                future = pool.submit(_descriptor, peer)
                pending[future] = item
                future.add_done_callback(demand.completed)
                if slow:
                    slow_pending.add(future)
                if not repeat:
                    originals.add(future)
            if not pending:
                break
            timeout = None
            if deadlines and len(pending) < MAX_FLEET_READS and deadlines[0][0] > now:
                timeout = max(0.0, deadlines[0][0] - time.time())
            for future in demand.wait(pending, requested, timeout):
                item = pending.pop(future)
                slow_pending.discard(future)
                originals.discard(future)
                yield item, future.result()
                key, _, registration = item
                if (originals or ordinary) and broker.roster._records.get(key) is registration:
                    schedule(item, True)


def _collect(broker, peers, registrations, now, demand):
    uncached = {}
    for (key, _, registration), value in _read_capabilities(broker, peers, registrations, now, demand):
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


def _report_late_failure(job):
    error = job.exception()
    if error is not None:
        # Even if no subsequent request observes the failure, report it
        # without including any peer's response body in the log.
        log.error("fleet capability scan failed: %s", type(error).__name__)


def observe_capabilities(broker, peers, now):
    """One scan, with a bounded wait for its first reader.

    A descriptor may itself call the fleet. Reentrant and overlapping reads
    never wait on the scan. Only the coordinator writes descriptor state.
    """
    demand = broker.__dict__.setdefault("_view_demand", _ViewDemand())
    if not broker._view_refresh_lock.acquire(blocking=False):
        demand.requested(now)
        return {}
    try:
        if demand.scan is not None:
            if not demand.scan.done():
                demand.requested(now)
                return {}
            prior, demand.scan = demand.scan, None
            prior.result()  # propagate any failure of the previous coordinator

        ttl = broker.capability_ttl_s
        if ttl > 0 and not any(_due(broker, key, now + min(5.0, ttl / 3)) for key in peers):
            return {}
        # Pair the roster with this view before any thread handoff.
        registrations = dict(broker.roster._records)
        if ttl <= 0:
            # This result belongs to this call only, with no later consumer.
            return _collect(broker, peers, registrations, now, demand)

        # No persistent thread, work queue or timer. A slow scan can finish
        # after the HTTP response. Other readers see its completed evidence.
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fleet-view")
        try:
            job = pool.submit(_collect, broker, peers, registrations, now, demand)
        finally:
            pool.shutdown(wait=False)
        completed, _ = wait([job], timeout=VIEW_WAIT_S)
        if completed:
            return job.result()
        demand.scan = job
        job.add_done_callback(_report_late_failure)
        return {}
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
