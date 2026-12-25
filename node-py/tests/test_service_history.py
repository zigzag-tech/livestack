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


def test_only_expensive_one_token_classifications_can_raise_a_charge():
    now = 0
    history = ServiceHistory(lambda: now)
    body = {"max_tokens": 1}

    def quote(cost=0.02, **extra):
        return history.quote("llm", dict(body, **extra), cost, classifier=True)

    for duration in [3] * 6 + [8] * 5:
        history.observe("llm", quote(), duration)
    assert quote()["samples"] == 11 and quote()["seconds"] == 0.02
    history.observe("llm", quote(), 8)
    # The lower median is 3, not the mean of the two middle observations.
    measured = quote()
    assert measured["source"] == "classifier_duration"
    assert measured["seconds"] == 3 and measured["decode_s"] == 0.02
    assert quote(1.5)["seconds"] == 1.5
    assert quote(17)["seconds"] == 8  # Existing p90 reduction still applies.
    for cost in (None, 0, -1, float("inf"), float("nan")):
        assert quote(cost)["seconds"] is cost
    assert history.quote("llm", {"max_completion_tokens": 1}, 0.02, classifier=True) == measured
    assert history.quote("elsewhere", body, 0.02, classifier=True)["samples"] == 0
    for extra in ({"stream": True}, {"max_tokens": 2}, {"n": 2}, {"max_tokens": True}):
        assert quote(**extra)["samples"] == 0
    plain = history.quote("llm", body, 0.02)
    assert plain["samples"] == 0 and plain["seconds"] == 0.02
    for _ in range(12):
        history.observe("llm", plain, 4)
        history.observe("llm", quote(max_tokens=2), 4)
    assert history.quote("llm", body, 0.02)["seconds"] == 0.02
    assert quote(max_tokens=2)["seconds"] == 0.02
    assert quote() == measured
    history.observe("llm", measured, 8)
    assert quote()["seconds"] == 5
    assert quote(2.5)["seconds"] == 2.5  # Apply the cap before checking the ratio.
    now = 3600
    assert quote()["samples"] == 0 and quote()["seconds"] == 0.02


def test_worker_publishes_only_a_current_classifier_cohort():
    now = 10.0
    history = ServiceHistory(lambda: now)
    def snapshot():
        return history.classifier_observation("u", "measured:test", wall=1000 + now)

    for _ in range(20):
        history.observe("u", {"limit": 1}, 99)
        history.observe("v", {"limit": 1, "classifier": True}, 99)
    def completed(duration):
        with history.routed_question(True) as receipt:
            history.observe("u", {"limit": 1, "classifier": True}, duration, receipt=receipt)

    for elapsed in range(1, 12):
        completed(elapsed)
    assert snapshot() is None
    now += 15
    completed(12)
    current = snapshot()
    assert current == {"value": 5.0, "cohort": "routed_single_classifier", "model_revision": "measured:test",
                       "measured_at": 1025, "ttl_s": 900, "sample_count": 12}
    now += 70
    assert snapshot() == current  # Publishing again does not renew the evidence.
    now += 830
    assert snapshot() is None
    now = 3607
    completed(2)
    assert snapshot()["ttl_s"] == 3
    now += 3
    assert snapshot() is None


def test_failed_or_ambiguous_receipts_never_confirm_and_capacity_recovers(caplog):
    """Deterministic cancellation after slot release and simultaneous receipt saturation."""
    import asyncio
    from contextlib import ExitStack

    history = ServiceHistory()
    price = {"limit": 1, "classifier": True}
    with ExitStack() as stack:
        tickets = {stack.enter_context(history.routed_question(True)) for _ in range(64)}
        assert len(tickets) == 64 and None not in tickets
        with history.routed_question(True) as refused:
            assert refused is None and "receipt capacity" in caplog.text
    for _ in range(12):
        with pytest.raises(asyncio.CancelledError), history.routed_question(True) as canceled:
            history.observe("u", price, 1, receipt=canceled)
            raise asyncio.CancelledError
        history.observe("u", price, 1, receipt=canceled)
        with history.routed_question(True) as ambiguous:
            for _ in range(3):
                history.observe("u", price, 1, receipt=ambiguous)
        with history.routed_question(True) as unrelated:
            history.observe("u", {"limit": 1}, 2, receipt=unrelated)
    assert history.classifier_observation("u", "m") is None
    for _ in range(12):
        with history.routed_question(True) as current:
            assert current
            history.observe("u", price, 4, receipt=current)
    result = history.classifier_observation("u", "m")
    assert result["sample_count"] == 12 and result["value"] == 4
