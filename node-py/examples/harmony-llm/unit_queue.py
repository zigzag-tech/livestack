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
from collections import deque
from contextlib import contextmanager
import heapq
import math
import threading
import time

DEFAULT_MAX_WAITING = 64
DEFAULT_MAX_WAIT_S = 300.0
URGENCY_FIELD = "yakgrid_urgency"
URGENCIES = {"interactive": 0, "normal": 1, "background": 2}
BACKGROUND_PATIENCE_S = 60.0


def urgency_of(body: dict | None) -> str:
    """How soon the caller needs this: `interactive`, `normal` (default) or `background`."""
    value = (body or {}).get(URGENCY_FIELD, "normal")
    if not isinstance(value, str) or value not in URGENCIES:
        raise ValueError(f"{URGENCY_FIELD} must be one of {', '.join(URGENCIES)}")
    return value


def queue_for_urgency(queue, urgency, short=False):
    """Quote only slots this request may use. Keep the sampled queue intact."""
    if not isinstance(queue, dict):
        return queue
    limited = queue.get("general_limit")
    if urgency == "normal" and limited is None:
        return queue
    offer = dict(queue)
    cap = queue.get("max_concurrent")
    if urgency == "background" and isinstance(cap, int) and cap > 1:
        offer["max_concurrent"] = cap - 1
    if limited is not None:
        if short:
            offer.update(queue["short_offer"])
        else:
            spare = int(urgency == "background" and limited > 1)
            room = max(0, limited - queue["general_in_flight"] - spare)
            offer["max_concurrent"] = min(offer["max_concurrent"], queue["in_flight"] + room)
        # Fleet saturation treats any waiter as a reason to avoid this node.
        # Keep the total, but count no blocker when the queue can start this
        # exact class and urgency now. A rounded forecast alone is not proof.
        if offer["waiting"] and offer["can_start"].get(urgency) is True:
            offer["waiting_total"] = offer["waiting"]
            offer["waiting"] = 0
    estimate = offer.get(f"estimated_{urgency}_wait_s")
    if isinstance(estimate, (float, int)) and math.isfinite(estimate) and estimate >= 0:
        offer["estimated_wait_s"] = estimate
    return offer


def view_for_urgency(view, urgency, short=False):
    """Use the same per-unit offers at the router and the serving node."""
    if not isinstance(view, dict) or not isinstance(view.get("hosts"), dict):
        return view

    def priced(inv):
        if not isinstance(inv, dict) or "queue" not in inv:
            return inv
        offer = queue_for_urgency(inv["queue"], urgency, short)
        return inv if offer is inv["queue"] else {**inv, "queue": offer}

    # Most units have no reserve. Copy only the branches with a changed
    # offer, preserving the cached fleet sample even for mixed versions.
    result = None
    for hid, host in view["hosts"].items():
        for i, node in enumerate(host.get("nodes") or []):
            original = node.get("inventory") if isinstance(node, dict) else None
            if not isinstance(original, dict):
                continue
            inv = priced(original)
            units = inv.get("units")
            if isinstance(units, dict):
                changed = {k: v for k, u in units.items() if (v := priced(u)) is not u}
                if changed:
                    inv = {**inv, "units": {**units, **changed}}
            if inv is original:
                continue
            if result is None:
                result = {**view, "hosts": dict(view["hosts"])}
            if result["hosts"][hid] is host:
                result["hosts"][hid] = {**host, "nodes": list(host["nodes"])}
            result["hosts"][hid]["nodes"][i] = {**node, "inventory": inv}
    return result if result is not None else view


def wait_budget(body: dict | None) -> float:
    value = (body or {}).get("yakgrid_max_wait_s", DEFAULT_MAX_WAIT_S)
    if (isinstance(value, bool) or not isinstance(value, (float, int))
            or not math.isfinite(value) or not 0 <= value <= 3600):
        raise ValueError("yakgrid_max_wait_s must be a finite number from 0 to 3600")
    return float(value)


class QueueFull(Exception):
    def __init__(self, message: str, detail: dict | None = None):
        super().__init__(message)
        self.detail = detail or {"error": "queue_full", "message": message}


class _ServiceTimes:
    """Per-unit successful slot times. All access under the queue condition."""

    def __init__(self):
        self._samples = {k: deque(maxlen=96) for k in (5, 6, 7)}

    def _recent(self, price, now):
        if price is None or not 32 <= price < 256:
            return None
        bucket = self._samples[5 if price < 64 else 6 if price < 128 else 7]
        while bucket and bucket[0][0] <= now - 3600:
            bucket.popleft()
        return bucket

    def observe(self, price, elapsed, now):
        bucket = self._recent(price, now)
        if bucket is not None and math.isfinite(elapsed) and elapsed > 0:
            bucket.append((now, elapsed))

    def remaining(self, price, age, now):
        bucket = self._recent(price, now)
        if not bucket or not 0 <= age < price:
            return None
        # A response that already outlasted a prior job cannot finish in
        # that job's time. Condition the percentile on still being busy.
        durations = sorted(length for _, length in bucket if length > age)
        if len(durations) < 20:
            return None
        duration = durations[math.ceil(0.75 * len(durations)) - 1]
        if 2 * duration > price:
            return None
        return duration - age, len(durations)


class _Ticket:
    def __init__(self, duration: float, urgency: str, now: float, deadline: float, detail: dict,
                 short: bool = False, price: float | None = None):
        self.price = price
        self.short = short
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


class QueueReceipt:
    """One request, scalar fields only. The demand log owns the snapshot."""

    def __init__(self, origin: float | None):
        self.origin = origin
        self.fields: dict = {}

    def offset(self, instant: float) -> int | None:
        return None if self.origin is None else round((instant - self.origin) * 1_000_000)

    def arrive(self, queue: "UnitQueue", started, now, urgency, budget, estimate):
        self.fields = {
            "arrival_us": self.offset(started), "urgency": urgency, "budget_s": budget,
            "capacity": queue.max_concurrent, "reserved": queue.short_slots,
            "active": len(queue._active), "waiting": len(queue._tickets),
            "ahead": len(queue._ahead(URGENCIES[urgency], now)),
            "estimate_s": round(estimate, 3), "effective_s": round(estimate, 3),
            "decision": None, "decision_us": None, "release_us": None,
        }

    def finish(self, decision: str, slot: "Slot | None" = None):
        # The disconnect watcher may discard an already granted slot. Preserve
        # both boundaries in that race, even for a request that returned 499.
        if not self.fields or self.fields["decision"] is not None:
            return
        self.fields["decision"] = decision
        self.fields["decision_us"] = self.offset(slot.started if slot else time.monotonic())
        if slot is not None:
            slot.receipt = self

    def snapshot(self):
        return dict(self.fields) if self.fields else None


class Slot:
    def __init__(self, queue: "UnitQueue", queue_ms: float, service_s: float = 60.0,
                 short: bool = False):
        self.short = short
        self._queue = queue
        self.queue_ms = queue_ms
        self.started = time.monotonic()
        self.expected_end = self.started + service_s
        self._released = False
        self.receipt: QueueReceipt | None = None
        self.price: float | None = None
        self._observed = False

    def observe_local_success(self):
        """Called only on complete local responses, before the slot is freed."""
        with self._queue._cv:
            if self._released or self._observed or self.short:
                return
            self._observed = True
            now = time.monotonic()
            self._queue._service_times.observe(self.price, now - self.started, now)

    def release(self) -> None:
        with self._queue._cv:
            if self._released:
                return
            self._released = True
            self._queue._give_back(self)


def validate_short_slots(value, capacity):
    if type(value) is not int or not 0 <= value < capacity:
        raise ValueError("short_slots must be a non-negative integer below max_concurrent")
    return value


class UnitQueue:
    def __init__(self, name: str, max_concurrent: int,
                 max_waiting: int = DEFAULT_MAX_WAITING, *, short_slots: int = 0):
        self.name = name
        self.max_concurrent = max(1, int(max_concurrent))
        self.max_waiting = max(1, int(max_waiting))
        self.short_slots = validate_short_slots(short_slots, self.max_concurrent)
        self.general_limit = self.max_concurrent - self.short_slots
        self._cv = threading.Condition()
        self._active: list[Slot] = []
        self._tickets: list[_Ticket] = []          # in arrival order
        self._service_times = _ServiceTimes()
        self._service_s = 60.0
        self._samples = 0

    def _room_for(self, rank: int, short: bool = False) -> bool:
        spare = 1 if rank == URGENCIES["background"] and self.max_concurrent > 1 else 0
        if len(self._active) >= self.max_concurrent - spare:
            return False
        if short or not self.short_slots:
            return True
        general = sum(not s.short for s in self._active)
        return general < self.general_limit - (spare if self.general_limit > 1 else 0)

    def _first(self, now: float) -> _Ticket | None:
        # A job that cannot consume reserved capacity cannot hold it idle.
        # min preserves arrival order within the same eligible rank.
        return min((t for t in self._tickets if self._room_for(t.rank(now), t.short)),
                   key=lambda t: t.rank(now), default=None)

    def _can_enter(self, rank: int, short: bool, now: float) -> bool:
        if not self._room_for(rank, short):
            return False
        head = self._first(now)
        return head is None or head.rank(now) > rank

    def _ahead(self, rank: int, now: float) -> list[_Ticket]:
        return [t for t in self._tickets if t.rank(now) <= rank]

    def _reserved_wait(self, now: float, rank: int, short: bool) -> float:
        # Two ceilings on one engine. Model only the heads of the two eligible
        # populations, preserving priority and FIFO whenever both can start.
        ends = [(s.short, occupied_until(now, s.started, s.expected_end)) for s in self._active]
        total = [at for _, at in ends] + [now] * (self.max_concurrent - len(ends))
        general = [at for small, at in ends if not small]
        general += [now] * (self.general_limit - len(general))
        heapq.heapify(total)
        heapq.heapify(general)

        def earliest(lanes, ticket):
            if ticket.rank(now) != URGENCIES["background"] or len(lanes) == 1:
                return lanes[0]
            return max(lanes[0], min(min(lanes[1:3]), ticket.since + BACKGROUND_PATIENCE_S))

        ordered = sorted(self._ahead(rank, now), key=lambda t: t.rank(now))
        incoming = _Ticket(0, next(k for k, v in URGENCIES.items() if v == rank), now, now, {}, short)
        ordered.append(incoming)
        waiting = {True: deque(), False: deque()}
        for i, ticket in enumerate(ordered):
            waiting[ticket.short].append((i, ticket))
        while True:
            choices = []
            for small, line in waiting.items():
                if not line:
                    continue
                i, ticket = line[0]
                start = earliest(total, ticket)
                if not small:
                    start = max(start, earliest(general, ticket))
                choices.append((start, i, small))
            start, _, small = min(choices)
            _, ticket = waiting[small].popleft()
            if ticket is incoming:
                return max(0.0, start - now)
            heapq.heapreplace(total, start + ticket.duration)
            if not small:
                heapq.heapreplace(general, start + ticket.duration)

    def _estimate(self, now: float, rank: int = URGENCIES["normal"], short: bool = False) -> float:
        if self.short_slots:
            return self._reserved_wait(now, rank, short)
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

    def has_capacity(self, urgency: str = "normal", short: bool = False) -> bool:
        """Would a request of this urgency start now? Background work may not take the
        last slot, so a unit with one slot free is full to it."""
        rank = URGENCIES[urgency]
        with self._cv:
            return self._can_enter(rank, short, time.monotonic())

    def _observed_wait(self, now, estimate, allowance, evidence, *, background):
        # Only estimate an empty waiting list on an unpartitioned engine.
        # Background needs two vacancies to keep interactive headroom.
        # A classifier at normal or interactive priority needs one.
        vacancies = [0.0] * (self.max_concurrent - len(self._active))
        support = []
        for slot in self._active:
            if slot.price is None:
                return estimate
            remaining = None if slot.short else self._service_times.remaining(
                slot.price, now - slot.started, now)
            if remaining is None:
                vacancies.append(occupied_until(now, slot.started, slot.expected_end) - now)
            else:
                seconds, count = remaining
                vacancies.append(seconds)
                support.append(count)
        measured = None
        if support:
            measured = heapq.nsmallest(2, vacancies)[1] if background else min(vacancies)
        use = measured is not None and measured <= allowance * 7 / 8
        if evidence is not None:
            evidence["background_wait" if background else "classifier_wait"] = {
                "estimate_s": round(estimate, 3),
                "observed_s": round(measured, 3) if measured is not None else None,
                "samples": min(support) if support else None,
                "used": use,
            }
        return measured if use else estimate

    def _slot(self, started: float, duration: float, short: bool = False,
              price: float | None = None) -> Slot:
        slot = Slot(self, (time.monotonic() - started) * 1000, duration, short)
        slot.price = price
        self._active.append(slot)
        return slot

    def _enter(self, started: float, service_s: float | None, max_wait_s: float,
               urgency: str, short: bool = False, evidence: dict | None = None,
               receipt: QueueReceipt | None = None) -> Slot | _Ticket:
        """Caller holds _cv. Sync and async admission share every bound."""
        duration = self._service_s if service_s is None else max(0.001, service_s)
        rank = URGENCIES[urgency]
        now = time.monotonic()
        immediate = self._can_enter(rank, short, now)
        estimate = 0.0 if immediate else self._estimate(now, rank, short)
        if receipt is not None:
            receipt.arrive(self, started, now, urgency, max_wait_s, estimate)
        if immediate:
            return self._slot(started, duration, short, service_s)
        detail = {"unit": self.name, "estimated_wait_s": round(estimate, 3),
                  "estimated_service_s": round(duration, 3), "max_wait_s": max_wait_s,
                  "urgency": urgency, "approximate": True}
        waiting = sum(t.urgency == "background" for t in self._tickets)
        if len(self._tickets) >= self.max_waiting or (
                urgency == "background" and waiting >= max(1, self.max_waiting // 2)):
            raise QueueFull(f"{self.name}: queue is full ({len(self._tickets)} waiting, "
                            f"max_concurrent {self.max_concurrent})", {**detail, "error": "queue_full"})
        if (short and 0 < max_wait_s < estimate and not self._tickets
                and not self.short_slots and self.max_concurrent > 1):
            # The server supplies the classifier price from the actual
            # one-label chat. An ordinary one-token request cannot opt in.
            background = urgency == "background"
            if ((background and max_wait_s <= 10) or
                    (urgency in ("normal", "interactive") and max_wait_s <= 30
                     and evidence is not None and evidence.get("classifier") is True
                     and evidence.get("limit") == 1 and evidence.get("single_question") is True)):
                estimate = self._observed_wait(now, estimate, max_wait_s, evidence, background=background)
                if receipt is not None:
                    receipt.fields["effective_s"] = round(estimate, 3)
        if estimate > max_wait_s or max_wait_s == 0:
            raise QueueFull(f"{self.name}: estimated wait exceeds caller budget",
                            {**detail, "error": "wait_budget_exceeded"})
        ticket = _Ticket(duration, urgency, started, started + max_wait_s, detail, short, service_s)
        self._tickets.append(ticket)
        return ticket

    def _wake_next(self) -> None:
        # Slot.release() can run on another thread. Only the first waiting
        # ticket can start. Its promotion, withdrawal or start wakes the next.
        self._cv.notify_all()
        if self._tickets:
            now = time.monotonic()
            head = self._first(now)
            if head is not None and head.wake is not None:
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
        if self._first(now) is ticket:
            slot = self._slot(ticket.since, ticket.duration, ticket.short, ticket.price)
            self._withdraw(ticket)
            return slot
        if ticket.rank(now) == URGENCIES["background"]:
            remaining = min(remaining, ticket.since + BACKGROUND_PATIENCE_S - now)
        return remaining

    def acquire(self, service_s: float | None = None,
                max_wait_s: float = DEFAULT_MAX_WAIT_S,
                cancel: threading.Event | None = None,
                urgency: str = "normal", *, short: bool = False) -> Slot:
        started = time.monotonic()
        with self._cv:
            if cancel is not None and cancel.is_set():
                raise asyncio.CancelledError()
            ticket = self._enter(started, service_s, max_wait_s, urgency, short)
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
                            urgency: str = "normal", *, short: bool = False,
                            evidence: dict | None = None, receipt: QueueReceipt | None = None) -> Slot:
        try:
            return await self._acquire_async(service_s, max_wait_s, urgency, short, evidence, receipt)
        except QueueFull as exc:
            if receipt is not None:
                receipt.finish(exc.detail["error"])
            raise
        except asyncio.CancelledError:
            if receipt is not None:
                receipt.finish("withdrawn")
            raise

    async def _acquire_async(self, service_s, max_wait_s, urgency, short, evidence, receipt) -> Slot:
        # Submit directly to the bounded queue. Waiting in asyncio.to_thread
        # first gave executor saturation an invisible, unbounded second queue.
        started = time.monotonic()
        loop = asyncio.get_running_loop()
        with self._cv:
            ticket = self._enter(started, service_s, max_wait_s, urgency, short, evidence, receipt)
            if isinstance(ticket, Slot):
                if receipt is not None:
                    receipt.finish("immediate", ticket)
                return ticket
            ready = asyncio.Event()
            ticket.wake = lambda: loop.call_soon_threadsafe(ready.set)
        try:
            while True:
                with self._cv:
                    result = self._advance(ticket)
                    if isinstance(result, Slot):
                        if receipt is not None:
                            receipt.finish("queued", result)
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
            if self._tickets or not self._room_for(URGENCIES["normal"]):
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
        released = time.monotonic()
        if slot.receipt is not None:
            slot.receipt.fields["release_us"] = slot.receipt.offset(released)
        elapsed = max(0.001, released - slot.started)
        self._service_s = elapsed if not self._samples else 0.8 * self._service_s + 0.2 * elapsed
        self._samples += 1
        self._wake_next()

    def status(self) -> dict:
        with self._cv:
            now = time.monotonic()
            extra = {}
            if self.short_slots:
                extra = {
                    "general_limit": self.general_limit,
                    "general_in_flight": sum(not s.short for s in self._active),
                    "can_start": {u: self._can_enter(rank, False, now) for u, rank in URGENCIES.items()},
                    "short_offer": {
                        "can_start": {u: self._can_enter(rank, True, now) for u, rank in URGENCIES.items()},
                        "estimated_wait_s": round(self._estimate(now, short=True), 3),
                        "estimated_background_wait_s": round(self._estimate(now, URGENCIES["background"], True), 3),
                        "estimated_interactive_wait_s": round(self._estimate(now, URGENCIES["interactive"], True), 3),
                    },
                }
            return {**extra, "in_flight": len(self._active), "waiting": len(self._tickets),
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
    def __init__(self, max_waiting: int = DEFAULT_MAX_WAITING, *, reserves=None):
        self._reserves = dict(reserves or {})
        self._max_waiting = max_waiting
        self._by_name: dict[str, UnitQueue] = {}
        self._lock = threading.Lock()

    def _queue(self, name: str, max_concurrent: int) -> UnitQueue:
        with self._lock:
            if name not in self._by_name:
                self._by_name[name] = UnitQueue(name, max_concurrent, self._max_waiting,
                                                short_slots=self._reserves.get(name, 0))
            return self._by_name[name]

    def acquire(self, name: str, max_concurrent: int, **kwargs) -> Slot:
        return self._queue(name, max_concurrent).acquire(**kwargs)

    async def acquire_async(self, name: str, max_concurrent: int, **kwargs) -> Slot:
        return await self._queue(name, max_concurrent).acquire_async(**kwargs)

    def try_acquire(self, name: str, max_concurrent: int) -> Slot | None:
        return self._queue(name, max_concurrent).try_acquire()

    def has_capacity(self, name: str, max_concurrent: int, urgency: str = "normal", short=False) -> bool:
        return self._queue(name, max_concurrent).has_capacity(urgency, short)

    def status(self, name: str, max_concurrent: int) -> dict:
        return self._queue(name, max_concurrent).status()
