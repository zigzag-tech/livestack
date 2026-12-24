"""Timing and retention boundaries require a controllable monotonic clock.
The proxy and its demand log are exercised in test_unit_queue.py.
"""
import pytest

from service_history import ServiceHistory
from unit_queue import QueueFull, UnitQueue


def test_recent_successes_are_exact_and_a_moderate_charge_is_preserved():
    history = ServiceHistory()
    body = {"max_tokens": 200}
    pending = history.quote("first", body, None)
    assert pending["source"] == "queue_default" and pending["seconds"] is None
    for _ in range(11):
        history.observe("first", pending, 4)
    assert history.quote("first", body, 50)["seconds"] == 50
    history.observe("first", pending, 90)
    # The nearest rank is 11 out of these 12 observations.
    assert history.quote("first", body, 50)["seconds"] == 4
    assert history.quote("first", body, 8)["seconds"] == 8
    assert history.quote("first", body, 3)["seconds"] == 3
    assert history.quote("first", body, None)["seconds"] is None
    assert history.quote("first", {"max_completion_tokens": 200}, 50)["seconds"] == 4
    assert history.quote("other", body, 50)["samples"] == 0
    assert history.quote("first", {"max_tokens": 199}, 50)["samples"] == 0
    for unsupported in (None, {}, {"max_tokens": True}, {"max_tokens": 0},
                        {"max_tokens": 257}, {"max_tokens": 200.0},
                        dict(body, stream=True), dict(body, stream=0),
                        dict(body, n=2), dict(body, best_of=2),
                        dict(body, n_predict=20), dict(body, max_completion_tokens=200)):
        quote = history.quote("first", unsupported, 50)
        assert quote["seconds"] == 50 and quote["limit"] is None
        history.observe("first", quote, 2)
    for invalid in (-1, 0, float("inf"), float("nan")):
        history.observe("first", pending, invalid)
    assert history.quote("first", body, 50)["samples"] == 12


def test_price_expires_even_if_the_engine_stops_serving_and_storage_is_bounded():
    now = 0
    history = ServiceHistory(lambda: now)
    body = {"max_tokens": 256}
    request = history.quote("llm", body, 20)
    for _ in range(120):
        history.observe("llm", request, 2)
    assert history.quote("llm", body, 20)["samples"] == 96
    now = 3599.99
    assert history.quote("llm", body, 20)["seconds"] == 2
    history.observe("llm", request, 1)
    now = 3600
    assert history.quote("llm", body, 20)["samples"] == 1
    assert history.quote("llm", body, 20)["seconds"] == 20
    for limit in range(1, 65):
        history.observe("llm", history.quote("llm", {"max_tokens": limit}, 50), 4)
    assert history.quote("llm", body, 20)["samples"] == 0
    assert history.quote("llm", {"max_tokens": 1}, 50)["samples"] == 1


def test_a_corrected_price_can_neither_give_away_a_slot_nor_extend_a_deadline():
    history = ServiceHistory()
    body = {"max_tokens": 140}
    for _ in range(12):
        history.observe("llm", history.quote("llm", body, 40), 0.001)
    price = history.quote("llm", body, 40)
    assert price["source"] == "short_duration"
    queue = UnitQueue("llm", 1)
    slot = queue.acquire(service_s=price["seconds"])
    try:
        with pytest.raises(QueueFull) as blocked:
            queue.acquire(max_wait_s=0.05, urgency="interactive")
        assert blocked.value.detail["error"] == "queue_deadline_exceeded"
        assert queue.status()["in_flight"] == 1 and queue.status()["waiting"] == 0
    finally:
        slot.release()
    assert queue.status()["in_flight"] == 0
