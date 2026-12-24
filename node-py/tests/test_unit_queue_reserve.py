"""Real concurrent admission in one unit. No external engines or shared traffic."""
import asyncio

import pytest

from unit_queue import QueueFull, UnitQueue, queue_for_urgency


def _hold(q, n):
    return [q.acquire(service_s=30, max_wait_s=0) for _ in range(n)]


def test_sustained_general_load_does_not_occupy_the_short_reserve():
    # Baseline with three general jobs has no room for a background answer.
    before = UnitQueue("baseline", 3)
    held = _hold(before, 3)
    with pytest.raises(QueueFull):
        before.acquire(max_wait_s=10, urgency="background")
    for slot in held:
        slot.release()
    q = UnitQueue("expanded", 5, short_slots=2)
    held = _hold(q, 3)
    with pytest.raises(QueueFull):
        q.acquire(urgency="interactive", max_wait_s=0)
    assert q.try_acquire() is None
    assert q.has_capacity("background", short=True)
    assert not q.has_capacity("interactive")
    view = q.status()
    general = queue_for_urgency(view, "interactive")
    small = queue_for_urgency(view, "background", short=True)
    assert (general["max_concurrent"], small["max_concurrent"]) == (3, 4)
    assert general["estimated_wait_s"] > 25 and small["estimated_wait_s"] == 0
    assert view["max_concurrent"] == 5 and view["in_flight"] == 3
    quick = q.acquire(service_s=4, urgency="background", max_wait_s=0, short=True)
    with pytest.raises(QueueFull):
        q.acquire(urgency="background", max_wait_s=0, short=True)
    person = q.acquire(service_s=1, urgency="interactive", max_wait_s=0, short=True)
    assert q.status()["in_flight"] == 5
    with pytest.raises(QueueFull):
        q.acquire(urgency="interactive", max_wait_s=0, short=True)
    for slot in [quick, person, *held]:
        slot.release()
    assert q.status()["in_flight"] == 0


def test_general_background_still_spares_a_general_slot():
    q = UnitQueue("worker", 5, short_slots=2)
    held = _hold(q, 2)
    with pytest.raises(QueueFull):
        q.acquire(max_wait_s=0, urgency="background")
    person = q.acquire(max_wait_s=0, urgency="interactive")
    for slot in [*held, person]:
        slot.release()


def test_an_older_ineligible_ticket_cannot_hold_reserved_capacity():
    async def exercise():
        q = UnitQueue("worker", 5, max_waiting=4, short_slots=2)
        held = _hold(q, 3)
        general = asyncio.create_task(q.acquire_async(max_wait_s=50, urgency="interactive"))
        await asyncio.sleep(0)
        assert q.status()["waiting"] == 1
        quick = await q.acquire_async(service_s=1, max_wait_s=0, urgency="background", short=True)
        person = await q.acquire_async(service_s=1, max_wait_s=0, urgency="interactive", short=True)
        waiting = [asyncio.create_task(q.acquire_async(max_wait_s=10, short=True)) for _ in range(2)]
        await asyncio.sleep(0)
        assert q.status()["waiting"] == 3 and not general.done()
        waiting[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting[0]
        person.release()
        admitted = await asyncio.wait_for(waiting[1], 1)
        assert not general.done() and q.status()["in_flight"] == 5
        held.pop().release()
        longer = await asyncio.wait_for(general, 1)
        assert q.status()["waiting"] == 0
        for slot in [*held, quick, admitted, longer]:
            slot.release()
        assert q.status()["in_flight"] == 0
    asyncio.run(exercise())


def test_short_work_can_borrow_unused_engine_capacity_without_overbooking():
    q = UnitQueue("worker", 5, short_slots=2)
    held = [q.acquire(short=True, max_wait_s=0) for _ in range(5)]
    assert not q.has_capacity("interactive") and not q.has_capacity("interactive", short=True)
    held.pop().release()
    held.append(q.acquire(max_wait_s=0))
    for slot in held:
        slot.release()


def test_bad_reservations_do_not_silently_change_the_engine_ceiling():
    for bad in (-1, None, 1.5, True, 5, "1"):
        with pytest.raises(ValueError, match="short_slots"):
            UnitQueue("worker", 5, short_slots=bad)


def test_request_shape_is_verified_locally():
    # Verifies ambiguous provider options before they can influence network admission.
    from bounded_text import bounded_text
    body = {"messages": [{"role": "user", "content": "a" * 8192}], "max_tokens": 256}
    assert bounded_text(body)
    assert bounded_text({**body, "max_tokens": 1, "structured_outputs": {"choice": ["a", "b"]},
                         "logprobs": True, "top_logprobs": 20, "continue_final_message": True,
                         "add_generation_prompt": False})
    for extra in [{"max_tokens": True}, {"n": 2}, {"stream": 0}, {"best_of": 2}, {"max_tokens": 257},
                  {"n_predict": 1024}, {"max_completion_tokens": 256}, {"tools": []},
                  {"messages": [{"role": "user", "content": "探" * 2800}]},
                  {"messages": [{"role": "user", "content": [{"type": "image_url"}]}]},
                  {"messages": [{"role": "user", "content": "a"}] * 33},
                  {"messages": [{"role": "tool", "content": "a"}]}, {"prompt": "a"},
                  {"messages": [{"role": "user", "content": "a", "tool_calls": []}]},
                  {"structured_outputs": {"choice": ["a" * 100]}}, {"chat_template": "override"},
                  {"short": True}, {"extra_body": {}}, {"max_tokens": 0}]:
        assert not bounded_text({**body, **extra}), extra.keys()
    assert not bounded_text({"messages": body["messages"]})


def test_unconfigured_normal_offers_share_the_original_sample():
    from unit_queue import view_for_urgency
    ordinary = {"queue": UnitQueue("u", 3).status()}
    inv = {"units": {"u": ordinary}}
    node = {"inventory": inv}
    view = {"hosts": {"host": {"nodes": [node]}}}
    assert view_for_urgency(view, "normal", short=True) is view
    inv["units"]["r"] = {"queue": UnitQueue("r", 5, short_slots=2).status()}
    quoted = view_for_urgency(view, "normal")["hosts"]["host"]["nodes"][0]["inventory"]
    assert quoted["units"]["u"] is ordinary
    assert quoted["units"]["r"]["queue"]["max_concurrent"] == 3
    assert inv["units"]["r"]["queue"]["max_concurrent"] == 5


def test_promotion_to_normal_still_obeys_the_general_ceiling(monkeypatch):
    import unit_queue
    monkeypatch.setattr(unit_queue, "BACKGROUND_PATIENCE_S", .04)

    async def run():
        q = UnitQueue("expanded", 5, short_slots=2)
        held = _hold(q, 3)
        # The short job may age into the final available slot, the long job cannot.
        held.append(q.acquire(max_wait_s=0, short=True))
        with pytest.raises(QueueFull):
            await q.acquire_async(urgency="background", max_wait_s=1)
        quick = await q.acquire_async(urgency="background", max_wait_s=1, short=True)
        assert quick.queue_ms >= 40 and q.status()["in_flight"] == 5
        for slot in [*held, quick]:
            slot.release()
        assert q.status()["waiting"] == q.status()["in_flight"] == 0
    asyncio.run(asyncio.wait_for(run(), 2))
