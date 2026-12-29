"""Classifier ticket admission on the actual HTTP and asynchronous queue paths."""
import asyncio
import json
import threading
import time
from pathlib import Path

import pytest

from test_unit_queue import _Sleepy, srv, upstream  # noqa: F401  imported pytest fixtures
from unit_queue import Queues, QueueFull, UnitQueue


@pytest.mark.parametrize("urgency", ["interactive", "normal"])
def test_one_classifier_can_wait_for_a_single_observed_opening(srv, upstream, monkeypatch, urgency):
    """Use the real classifier, admission, engine HTTP, and demand record."""
    import httpx
    from fastapi.testclient import TestClient

    class Loopback:
        async def post(self, url, **kwargs):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=srv.app)) as client:
                return await client.post(url, **kwargs)

    async def local():
        return Loopback()

    name = "llm_serial"
    queues = Queues()
    monkeypatch.setattr(srv, "_shared_client", local)
    monkeypatch.setattr(srv, "_QUEUES", queues)
    monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: {name}))
    monkeypatch.setattr(srv, "_max_concurrent", lambda unit: 3)
    monkeypatch.setattr(srv, "_service_estimate", lambda unit, body: 80 if body["max_tokens"] == 4096 else 2)
    monkeypatch.setattr(_Sleepy, "delay", .4)
    body = {"model": "local", "harmony_urgency": urgency, "harmony_max_wait_s": 30,
            "state": {"turn": "The build is ready to inspect."},
            "questions": {"next": {"type": "choice", "instructions": "Choose a check",
                                   "criteria": {"a": "inspect build", "b": "inspect report"}}}}
    text = {"model": "local", "messages": [{"role": "user", "content": "check"}],
            "harmony_urgency": urgency, "harmony_max_wait_s": 30}
    routed = {"x-harmony-routed": "entry;expect=warm;v=1"}
    with TestClient(srv.app) as client:
        for _ in range(20):
            assert client.post("/v1/chat/completions", json={**text, "max_tokens": 4096}).status_code == 200
        # Only one slot has enough comparable service. It suffices for a
        # classifier. Plain text and an expired request may not take it.
        held = [queues.acquire(name, 3, service_s=price) for price in [300, 300, 80]]
        observed = threading.Event()

        def release_when_waiting():
            until = time.monotonic() + 1
            while time.monotonic() < until:
                if queues.status(name, 3)["waiting"] == 1:
                    observed.set()
                    break
                time.sleep(.002)
            held[-1].release()

        watcher = threading.Thread(target=release_when_waiting)
        try:
            assert client.post("/v1/chat/completions", json={**text, "max_tokens": 1}).status_code == 429
            assert client.post("/v1/classifier", json={**body, "harmony_max_wait_s": 0}).status_code == 429
            # An origin label, a made-up receipt or a batch of questions
            # cannot qualify. Start each control with fresh capacity evidence.
            multi = {"next": body["questions"]["next"], "also": body["questions"]["next"]}
            for path, query, headers in [
                ("/v1/chat/completions", {**text, "max_tokens": 1},
                 {**routed, "x-harmony-origin": "classifier", "x-harmony-slot-receipt": "0" * 32}),
                ("/v1/classifier", {**body, "questions": multi}, routed),
                ("/v1/classifier", body, {}),
            ]:
                held[-1].release()
                held[-1] = queues.acquire(name, 3, service_s=80)
                denied = client.post(path, headers=headers, json={**query, "harmony_max_wait_s": 1.5})
                assert denied.status_code == 429
                # Demand below distinguishes immediate refusal from queue
                # expiry without using a wall-clock timing assertion.
            assert len(_Sleepy.seen) == 20
            # The observed cohort lasts ~400 ms. Begin a new paid slot
            # after the refusal controls so their HTTP time cannot age
            # that slot past all of its supporting observations.
            held[-1].release()
            held[-1] = queues.acquire(name, 3, service_s=80)
            watcher.start()
            ranked = client.post("/v1/classifier", headers=routed, json=body)
            assert ranked.status_code == 200, ranked.text
            assert observed.is_set()
            assert queues.status(name, 3)["in_flight"] == 2
            assert queues.status(name, 3)["waiting"] == 0
            assert len(_Sleepy.seen) == 21
        finally:
            if watcher.ident is not None:
                watcher.join(2)
            for slot in held:
                slot.release()
    srv.DEMAND.flush()
    rows = [json.loads(line) for line in Path(srv.DEMAND.path).read_text().splitlines()][-6:]
    assert [row["http_status"] for row in rows] == [429] * 5 + [200]
    assert all("classifier_wait" not in row["service_price"] for row in rows[:-1])
    last = rows[-1]
    assert last["route"] == "classifier" and last["queue_ms"] is not None
    check = last["service_price"]["classifier_wait"]
    assert last["service_price"]["single_question"] is True
    assert check["used"] and check["samples"] == 20 and check["estimate_s"] > 30
    assert 0 < check["observed_s"] <= 26.25
    receipt = last["local_queue"]
    assert receipt["estimate_s"] == check["estimate_s"]
    assert receipt["effective_s"] == check["observed_s"]
    assert receipt["arrival_us"] <= receipt["decision_us"] <= receipt["release_us"]


def busy(*, n=20, price=80, duration=4, capacity=3, reserved=0):
    # Only a direct queue control can force exact history and slot prices.
    queue = UnitQueue("classifier", capacity, short_slots=reserved)
    for _ in range(n):
        queue._service_times.observe(80, duration, time.monotonic())
    held = [queue.acquire(service_s=price, short=i < reserved) for i in range(capacity)]
    return queue, held


def test_classifier_cannot_open_an_unproven_wait():
    async def check():
        for args, key in [
                (dict(n=19), {}), (dict(capacity=1), {}), (dict(reserved=1), {}),
                (dict(price=None), {}), (dict(duration=28), {}),
                ({}, {"evidence": {"limit": 1, "classifier": True}}),
                ({}, {"short": False}), ({}, {"max_wait_s": 30.01}),
                ({}, {"max_wait_s": 0}), ({}, {"evidence": {"limit": 1}}),
                ({}, {"evidence": {"limit": 2, "classifier": True, "single_question": True}})]:
            queue, held = busy(**args)
            kwargs = dict(service_s=2, short=True, max_wait_s=30, urgency="interactive",
                          evidence={"classifier": True, "limit": 1, "single_question": True})
            kwargs.update(key)
            try:
                with pytest.raises(QueueFull) as err:
                    await asyncio.wait_for(queue.acquire_async(**kwargs), .5)
                assert err.value.detail["error"] == "wait_budget_exceeded"
                assert queue.status()["waiting"] == 0
            finally:
                for slot in held:
                    slot.release()

    asyncio.run(check())


def test_classifier_deadlines_and_ticket_order_are_authoritative():
    async def check():
        queue, held = busy(duration=.08)
        def classify(budget, urgency="normal"):
            return queue.acquire_async(2, budget, urgency, short=True,
                                       evidence={"classifier": True, "limit": 1, "single_question": True})
        try:
            job = asyncio.create_task(classify(.25))
            await asyncio.sleep(0)
            assert queue.status()["waiting"] == 1
            with pytest.raises(QueueFull) as other:
                await classify(30, "interactive")
            assert other.value.detail["error"] == "wait_budget_exceeded"
            with pytest.raises(QueueFull) as expired:
                await asyncio.wait_for(job, 1)
            assert expired.value.detail["error"] == "queue_deadline_exceeded"
            assert queue.status()["waiting"] == 0 and queue.status()["in_flight"] == 3
            for slot in held:
                slot.release()
            queue, held = busy(duration=4)
            job = asyncio.create_task(classify(30))
            await asyncio.sleep(0)
            assert queue.status()["waiting"] == 1
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
            assert queue.status()["waiting"] == 0 and queue.status()["in_flight"] == 3
            job = asyncio.create_task(classify(30))
            await asyncio.sleep(0)
            person = asyncio.create_task(queue.acquire_async(1, 100, "interactive", short=True))
            await asyncio.sleep(0)
            assert queue.status()["waiting"] == 2
            held.pop().release()
            foreground = await asyncio.wait_for(person, 1)
            assert not job.done()
            foreground.release()
            (await asyncio.wait_for(job, 1)).release()
        finally:
            for slot in held:
                slot.release()

    asyncio.run(check())
