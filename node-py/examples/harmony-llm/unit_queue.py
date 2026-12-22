"""Bounded admission with estimated waits, caller-owned deadlines and urgency.

The most urgent waiter goes first, FIFO within an urgency. `background` work
never takes a multi-slot unit's last free slot, so someone waiting for an answer
does not queue behind a batch; after BACKGROUND_PATIENCE_S it counts as normal,
so a busy unit delays it but cannot starve it.

Estimates are approximate: overdue work retains a bounded occupancy estimate;
queued work is placed on the earliest available batch slot. Actual elapsed
service times update an EWMA, used explicitly as a bootstrap when no token-rate
measurement exists. A deadline is enforced even if that estimate proves wrong.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import contextmanager
import heapq
import math
import threading
import time

DEFAULT_MAX_WAITING = 64
DEFAULT_MAX_WAIT_S = 300.0
URGENCY_FIELD = "harmony_urgency"
URGENCIES = {"interactive": 0, "normal": 1, "background": 2}
BACKGROUND_PATIENCE_S = 60.0


def urgency_of(body: dict | None) -> str:
    """How soon the caller needs this: `interactive`, `normal` (default) or `background`."""
    value = (body or {}).get(URGENCY_FIELD, "normal")
    if not isinstance(value, str) or value not in URGENCIES:
        raise ValueError(f"{URGENCY_FIELD} must be one of {', '.join(URGENCIES)}")
    return value


def queue_for_urgency(queue, urgency):
    """Quote only slots this request may use. Keep the sampled queue intact."""
    if urgency == "normal" or not isinstance(queue, dict):
        return queue
    offer = dict(queue)
    cap = queue.get("max_concurrent")
    if urgency == "background" and isinstance(cap, int) and cap > 1:
        offer["max_concurrent"] = cap - 1
    estimate = queue.get(f"estimated_{urgency}_wait_s")
    if isinstance(estimate, (float, int)) and math.isfinite(estimate) and estimate >= 0:
        offer["estimated_wait_s"] = estimate
    return offer


def view_for_urgency(view, urgency):
    """Use the same per-unit offers at the router and the serving node."""
    if urgency == "normal" or not isinstance(view, dict) or not isinstance(view.get("hosts"), dict):
        return view

    def priced(inv):
        if isinstance(inv, dict) and "queue" in inv:
            return {**inv, "queue": queue_for_urgency(inv["queue"], urgency)}
        return inv

    hosts = {}
    for hid, host in view["hosts"].items():
        nodes = []
        for node in host.get("nodes") or []:
            inv = node.get("inventory") if isinstance(node, dict) else None
            if isinstance(inv, dict):
                inv = priced(inv)
                if isinstance(inv.get("units"), dict):
                    inv = {**inv, "units": {k: priced(u) for k, u in inv["units"].items()}}
                node = {**node, "inventory": inv}
            nodes.append(node)
        hosts[hid] = {**host, "nodes": nodes}
    return {**view, "hosts": hosts}


def wait_budget(body: dict | None) -> float:
    value = (body or {}).get("harmony_max_wait_s", DEFAULT_MAX_WAIT_S)
    if (isinstance(value, bool) or not isinstance(value, (float, int))
            or not math.isfinite(value) or not 0 <= value <= 3600):
        raise ValueError("harmony_max_wait_s must be a finite number from 0 to 3600")
    return float(value)


class QueueFull(Exception):
    def __init__(self, message: str, detail: dict | None = None):
        super().__init__(message)
        self.detail = detail or {"error": "queue_full", "message": message}


class _Ticket:
    def __init__(self, duration: float, urgency: str, now: float, deadline: float, detail: dict):
        self.deadline, self.detail = deadline, detail
        self.wake: Callable[[], None] | None = None
        self.duration, self.urgency, self.since = duration, urgency, now

    def rank(self, now: float) -> int:
        if self.urgency == "background" and now - self.since >= BACKGROUND_PATIENCE_S:
            return URGENCIES["normal"]
        return URGENCIES[self.urgency]


def occupied_until(now: float, started: float, expected_end: float) -> float:
    """Forecast an occupied slot. Only its actual release makes it free.

    At a missed estimate, half the observed elapsed time reduced residual
    error for short and long workers in chronological service probes.
    Cap it at one bootstrap interval. A queued job with a future start
    still contributes only its declared service time.
    """
    if expected_end > now:
        return expected_end
    return now + min(60.0, max(0.001, (now - started) / 2))


class Slot:
    def __init__(self, queue: "UnitQueue", queue_ms: float, service_s: float = 60.0):
        self._queue = queue
        self.queue_ms = queue_ms
        self.started = time.monotonic()
        self.expected_end = self.started + service_s
        self._released = False

    def release(self) -> None:
        with self._queue._cv:
            if self._released:
                return
            self._released = True
            self._queue._give_back(self)


class UnitQueue:
    def __init__(self, name: str, max_concurrent: int,
                 max_waiting: int = DEFAULT_MAX_WAITING):
        self.name = name
        self.max_concurrent = max(1, int(max_concurrent))
        self.max_waiting = max(1, int(max_waiting))
        self._cv = threading.Condition()
        self._active: list[Slot] = []
        self._tickets: list[_Ticket] = []          # in arrival order
        self._service_s = 60.0
        self._samples = 0

    def _room_for(self, rank: int) -> bool:
        spare = 1 if rank == URGENCIES["background"] and self.max_concurrent > 1 else 0
        return len(self._active) < self.max_concurrent - spare

    def _ahead(self, rank: int, now: float) -> list[_Ticket]:
        return [t for t in self._tickets if t.rank(now) <= rank]

    def _estimate(self, now: float, rank: int = URGENCIES["normal"]) -> float:
        lanes = [occupied_until(now, s.started, s.expected_end) for s in self._active]
        lanes += [now] * (self.max_concurrent - len(lanes))
        heapq.heapify(lanes)

        def earliest(priority, since):
            if priority != URGENCIES["background"] or len(lanes) == 1:
                return lanes[0]
            # A background ticket needs two free lanes until it ages to normal.
            # The smaller child of the heap root is the second free lane.
            second = min(lanes[1:3])
            return max(lanes[0], min(second, since + BACKGROUND_PATIENCE_S))

        for t in sorted(self._ahead(rank, now), key=lambda t: t.rank(now)):
            heapq.heapreplace(lanes, earliest(t.rank(now), t.since) + t.duration)
        return max(0.0, earliest(rank, now) - now)

    def has_capacity(self, urgency: str = "normal") -> bool:
        """Would a request of this urgency start now? Background work may not take the
        last slot, so a unit with one slot free is full to it."""
        rank = URGENCIES[urgency]
        with self._cv:
            return self._room_for(rank) and not self._ahead(rank, time.monotonic())

    def _slot(self, started: float, duration: float) -> Slot:
        slot = Slot(self, (time.monotonic() - started) * 1000, duration)
        self._active.append(slot)
        return slot

    def _enter(self, started: float, service_s: float | None, max_wait_s: float,
               urgency: str) -> Slot | _Ticket:
        """Caller holds _cv. Sync and async admission share every bound."""
        duration = self._service_s if service_s is None else max(0.001, service_s)
        rank = URGENCIES[urgency]
        now = time.monotonic()
        if not self._ahead(rank, now) and self._room_for(rank):
            return self._slot(started, duration)
        estimate = self._estimate(now, rank)
        detail = {"unit": self.name, "estimated_wait_s": round(estimate, 3),
                  "estimated_service_s": round(duration, 3), "max_wait_s": max_wait_s,
                  "urgency": urgency, "approximate": True}
        waiting = sum(t.urgency == "background" for t in self._tickets)
        if len(self._tickets) >= self.max_waiting or (
                urgency == "background" and waiting >= max(1, self.max_waiting // 2)):
            raise QueueFull(f"{self.name}: queue is full ({len(self._tickets)} waiting, "
                            f"max_concurrent {self.max_concurrent})", {**detail, "error": "queue_full"})
        if estimate > max_wait_s or max_wait_s == 0:
            raise QueueFull(f"{self.name}: estimated wait exceeds caller budget",
                            {**detail, "error": "wait_budget_exceeded"})
        ticket = _Ticket(duration, urgency, started, started + max_wait_s, detail)
        self._tickets.append(ticket)
        return ticket

    def _wake_next(self) -> None:
        # Slot.release() can run on another thread. Only the first waiting
        # ticket can start. Its promotion, withdrawal or start wakes the next.
        self._cv.notify_all()
        if self._tickets:
            now = time.monotonic()
            head = min(self._tickets, key=lambda t: t.rank(now))
            if head.wake is not None:
                head.wake()

    def _withdraw(self, ticket: _Ticket) -> None:
        if ticket in self._tickets:
            self._tickets.remove(ticket)
            self._wake_next()

    def _advance(self, ticket: _Ticket) -> Slot | float:
        now = time.monotonic()
        remaining = ticket.deadline - now
        if remaining <= 0:
            raise QueueFull(f"{self.name}: queue deadline exceeded",
                            {**ticket.detail, "error": "queue_deadline_exceeded"})
        first = min(self._tickets, key=lambda t: t.rank(now))
        if first is ticket and self._room_for(ticket.rank(now)):
            slot = self._slot(ticket.since, ticket.duration)
            self._withdraw(ticket)
            return slot
        if ticket.rank(now) == URGENCIES["background"]:
            remaining = min(remaining, ticket.since + BACKGROUND_PATIENCE_S - now)
        return remaining

    def acquire(self, service_s: float | None = None,
                max_wait_s: float = DEFAULT_MAX_WAIT_S,
                cancel: threading.Event | None = None,
                urgency: str = "normal") -> Slot:
        started = time.monotonic()
        with self._cv:
            if cancel is not None and cancel.is_set():
                raise asyncio.CancelledError()
            ticket = self._enter(started, service_s, max_wait_s, urgency)
            if isinstance(ticket, Slot):
                return ticket
            try:
                while True:
                    if cancel is not None and cancel.is_set():
                        raise asyncio.CancelledError()
                    result = self._advance(ticket)
                    if isinstance(result, Slot):
                        return result
                    self._cv.wait(min(result, 0.1) if cancel is not None else result)
            finally:
                self._withdraw(ticket)

    async def acquire_async(self, service_s: float | None = None,
                            max_wait_s: float = DEFAULT_MAX_WAIT_S,
                            urgency: str = "normal") -> Slot:
        # Submit directly to the bounded queue. Waiting in asyncio.to_thread
        # first gave executor saturation an invisible, unbounded second queue.
        started = time.monotonic()
        loop = asyncio.get_running_loop()
        with self._cv:
            ticket = self._enter(started, service_s, max_wait_s, urgency)
            if isinstance(ticket, Slot):
                return ticket
            ready = asyncio.Event()
            ticket.wake = lambda: loop.call_soon_threadsafe(ready.set)
        try:
            while True:
                with self._cv:
                    result = self._advance(ticket)
                    if isinstance(result, Slot):
                        return result
                    ready.clear()
                # A promotion or deadline also applies if no slot is released.
                alarm = loop.call_later(result, ready.set)
                try:
                    await ready.wait()
                finally:
                    alarm.cancel()
        finally:
            with self._cv:
                self._withdraw(ticket)

    def try_acquire(self) -> Slot | None:
        with self._cv:
            if self._tickets or len(self._active) >= self.max_concurrent:
                return None
            return self._slot(time.monotonic(), self._service_s)

    @contextmanager
    def admit(self):
        slot = self.acquire()
        try:
            yield slot
        finally:
            slot.release()

    def _give_back(self, slot: Slot) -> None:
        self._active.remove(slot)
        elapsed = max(0.001, time.monotonic() - slot.started)
        self._service_s = elapsed if not self._samples else 0.8 * self._service_s + 0.2 * elapsed
        self._samples += 1
        self._wake_next()

    def status(self) -> dict:
        with self._cv:
            now = time.monotonic()
            return {"in_flight": len(self._active), "waiting": len(self._tickets),
                    "waiting_background": sum(t.urgency == "background" for t in self._tickets),
                    "max_concurrent": self.max_concurrent, "max_waiting": self.max_waiting,
                    "estimated_wait_s": round(self._estimate(now), 3),
                    "estimated_background_wait_s": round(self._estimate(now, URGENCIES["background"]), 3),
                    "estimated_interactive_wait_s": round(self._estimate(now, URGENCIES["interactive"]), 3),
                    "estimated_service_s": round(self._service_s, 3),
                    "service_samples": self._samples,
                    "estimate_source": "elapsed_service_ewma" if self._samples else "bootstrap_60s",
                    "approximate": True, "default_max_wait_s": DEFAULT_MAX_WAIT_S}


class Queues:
    def __init__(self, max_waiting: int = DEFAULT_MAX_WAITING):
        self._max_waiting = max_waiting
        self._by_name: dict[str, UnitQueue] = {}
        self._lock = threading.Lock()

    def _queue(self, name: str, max_concurrent: int) -> UnitQueue:
        with self._lock:
            if name not in self._by_name:
                self._by_name[name] = UnitQueue(name, max_concurrent, self._max_waiting)
            return self._by_name[name]

    def acquire(self, name: str, max_concurrent: int, **kwargs) -> Slot:
        return self._queue(name, max_concurrent).acquire(**kwargs)

    async def acquire_async(self, name: str, max_concurrent: int, **kwargs) -> Slot:
        return await self._queue(name, max_concurrent).acquire_async(**kwargs)

    def try_acquire(self, name: str, max_concurrent: int) -> Slot | None:
        return self._queue(name, max_concurrent).try_acquire()

    def has_capacity(self, name: str, max_concurrent: int, urgency: str = "normal") -> bool:
        return self._queue(name, max_concurrent).has_capacity(urgency)

    def status(self, name: str, max_concurrent: int) -> dict:
        return self._queue(name, max_concurrent).status()
