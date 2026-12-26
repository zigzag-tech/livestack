"""Only the exact monotonic history and concurrency boundaries need a direct test.
The live HTTP queue, demand rows and server observation are covered in test_unit_queue.
"""
import asyncio
import time

import pytest

from unit_queue import QueueFull, UnitQueue, _ServiceTimes


def test_condition_on_elapsed_time_and_never_cross_estimate_bands():
    history = _ServiceTimes()
    for _ in range(19):
        history.observe(64, 7, 100)
    for _ in range(40):
        history.observe(63, 3, 100)
        history.observe(128, 4, 100)
        history.observe(70, 2, 100)
    assert history.remaining(65, 2, 200) is None
    history.observe(127, 40, 100)
    assert history.remaining(65, 2, 200) == (5, 20)
    assert history.remaining(64, 7, 200) is None
    assert history.remaining(65, 2, 3700) is None
    # A small majority cannot force an optimistic estimate. At nearest
    # rank 15, six long completions make a twofold reduction unsupported.
    for length in [8] * 14 + [40] * 6:
        history.observe(64, length, 4000)
    assert history.remaining(64, 0, 4000) is None
    assert history.remaining(80, 0, 4000) == (40, 20)


def test_only_completed_local_slots_count_once_and_the_sample_is_bounded():
    q = UnitQueue("unit", 3)
    for _ in range(100):
        unobserved = q.acquire(service_s=65)
        unobserved.release()
        unobserved.observe_local_success()
        short = q.acquire(service_s=65, short=True)
        short.observe_local_success()
        short.release()
    assert q._service_times.remaining(65, 0, time.monotonic()) is None
    for _ in range(19):
        held = q.acquire(service_s=65)
        held.started -= 8
        held.observe_local_success()
        held.observe_local_success()
        held.release()
    assert q._service_times.remaining(65, 0, time.monotonic()) is None
    for _ in range(110):
        held = q.acquire(service_s=65)
        held.started -= 1
        held.observe_local_success()
        held.release()
    duration, n = q._service_times.remaining(65, 0, time.monotonic())
    assert n == 96 and 1 <= duration < 2
    assert UnitQueue("other", 3)._service_times.remaining(65, 0, time.monotonic()) is None


def busy(duration, *, reserve=0, unpriced=False):
    q = UnitQueue("unit", 3, short_slots=reserve)
    for _ in range(20):
        q._service_times.observe(65, duration, time.monotonic())
    held = [q.acquire(service_s=65), q.acquire(service_s=None if unpriced else 65)]
    return q, held


def test_keep_the_existing_refusal_when_a_margin_or_a_required_fact_is_missing():
    for kw, extra in [
            ({"max_wait_s": 0}, {}), ({"max_wait_s": 11}, {}),
            ({"short": False}, {}), ({}, {"reserve": 1}), ({}, {"unpriced": True}),
            ({}, {"duration": 9.5})]:
        q, held = busy(**{"duration": 2, **extra})
        try:
            with pytest.raises(QueueFull) as error:
                q.acquire(**{"max_wait_s": 10, "urgency": "background", "short": True, **kw})
            assert error.value.detail["error"] == "wait_budget_exceeded"
            assert q.status()["waiting"] == 0
        finally:
            for slot in held:
                slot.release()


def test_corrected_ticket_never_steals_capacity_or_survives_expiry_or_disconnect():
    async def check():
        q, held = busy(0.1)
        audit = {}
        try:
            job = asyncio.create_task(q.acquire_async(1, 0.25, "background", short=True, evidence=audit))
            await asyncio.sleep(0)
            assert q.status()["waiting"] == 1 and audit["background_wait"]["used"]
            with pytest.raises(QueueFull) as blocked:
                await q.acquire_async(1, 1, "background", short=True)
            assert blocked.value.detail["error"] == "wait_budget_exceeded"
            person = await q.acquire_async(1, 0, "interactive", short=True)
            person.release()
            with pytest.raises(QueueFull) as expiry:
                await asyncio.wait_for(job, 1)
            assert expiry.value.detail["error"] == "queue_deadline_exceeded"
            assert q.status()["waiting"] == 0
        finally:
            for s in held:
                s.release()

        q, held = busy(3)
        try:
            job = asyncio.create_task(q.acquire_async(1, 10, "background", short=True))
            await asyncio.sleep(0)
            assert q.status()["waiting"] == 1
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
            assert q.status()["waiting"] == 0 and q.status()["in_flight"] == 2
        finally:
            for s in held:
                s.release()

    asyncio.run(check())
