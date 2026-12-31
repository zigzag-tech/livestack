"""Per-unit admission (design §4a): `max_concurrent` in flight, a bounded FIFO
of waiters, and a 429 with the queue state beyond the bound.

The engine's own admission limit is the number — `--max-num-seqs` for vLLM,
`--parallel` for Strata — and the queue exists so requests stop piling into an
engine that is already at it. A unit with a queue of its own is not a shortcut
for the router either: the resident-reuse optimisation applies only below the
limit with an EMPTY queue.
"""
import importlib.util
import json
import math
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from unit_queue import DEFAULT_MAX_WAITING, Queues, QueueFull, QueueReceipt, UnitQueue

HERE = Path(__file__).resolve().parents[1] / "examples" / "yakgrid-llm" / "server.py"


# -- the queue itself --------------------------------------------------------

def test_an_overdue_request_still_occupies_its_real_slot():
    # Move the slot's clock origin instead of blocking a test engine for
    # minutes. Admission, urgency, the estimates and the release are real.
    q = UnitQueue("u", 2)
    overdue = q.acquire(service_s=10)
    overdue.started -= 180
    overdue.expected_end -= 180
    status = q.status()
    assert status["estimated_interactive_wait_s"] == 0
    assert status["estimated_background_wait_s"] == pytest.approx(60, abs=0.1)
    other = q.acquire(service_s=10, urgency="interactive")
    assert 9 <= q.status()["estimated_wait_s"] <= 10
    other.started -= 80
    other.expected_end -= 80
    status = q.status()
    assert status["estimated_interactive_wait_s"] == pytest.approx(40, abs=1)
    assert status["estimated_wait_s"] == status["estimated_interactive_wait_s"]
    with pytest.raises(QueueFull) as exc:
        q.acquire(max_wait_s=0.1, urgency="interactive")
    assert exc.value.detail["error"] == "wait_budget_exceeded"
    assert exc.value.detail["estimated_wait_s"] == pytest.approx(40, abs=1)
    other.release()
    assert q.status()["estimated_interactive_wait_s"] == 0
    overdue.release()
    assert q.status()["estimated_background_wait_s"] == 0


def test_immediate_slots_share_capacity_and_release_idempotently():
    q = Queues()
    first = q.try_acquire("llm", 1)
    assert first is not None
    assert q.try_acquire("llm", 1) is None
    assert q.status("llm", 1)["waiting"] == 0
    first.release()
    first.release()
    second = q.try_acquire("llm", 1)
    assert second is not None
    assert q.status("llm", 1)["in_flight"] == 1
    second.release()


def test_immediate_admission_does_not_skip_a_legacy_fifo_waiter():
    q = UnitQueue("llm", 1)
    held = q.acquire()
    received = []
    waiter = threading.Thread(target=lambda: received.append(q.acquire()))
    waiter.start()
    try:
        # The real condition wait is bounded by the held slot. Observe the
        # public status, not a fake queue, before exercising immediate admission.
        until = time.monotonic() + 1
        while q.status()["waiting"] != 1 and time.monotonic() < until:
            time.sleep(0.005)
        assert q.status()["waiting"] == 1
        assert q.try_acquire() is None
    finally:
        held.release()
        waiter.join(1)
        for slot in received:
            slot.release()
    assert len(received) == 1 and q.status()["in_flight"] == 0

def test_at_most_max_concurrent_in_flight_and_the_rest_wait():
    q = UnitQueue("llm", max_concurrent=1)
    a = q.acquire()
    assert q.has_capacity() is False
    order = []
    t = threading.Thread(target=lambda: (order.append(q.acquire()), order[-1].release()))
    t.start()
    time.sleep(0.1)
    assert order == []                       # second request WAITS, not errors
    a.release()
    t.join(2)
    assert len(order) == 1
    assert order[0].queue_ms > 50            # the wait is measured, not implied


def test_the_bound_is_bounded_fifo_and_the_overflow_names_the_state():
    q = UnitQueue("llm", max_concurrent=1, max_waiting=2)
    held = q.acquire()
    go = threading.Event()

    def waiter():
        slot = q.acquire()
        go.wait(5)
        slot.release()

    ts = [threading.Thread(target=waiter) for _ in range(2)]
    for t in ts:
        t.start()
    deadline = time.time() + 5
    while q.status()["waiting"] < 2 and time.time() < deadline:
        time.sleep(0.01)
    assert q.status()["waiting"] == 2         # both waiters are queued
    with pytest.raises(QueueFull) as e:
        q.acquire()
    assert "queue is full" in str(e.value)    # the reason a caller is shown
    assert "waiting" in str(e.value) and "max_concurrent" in str(e.value)
    held.release()
    go.set()
    for t in ts:
        t.join(5)
    assert q.status()["in_flight"] == 0


def test_default_bound_is_64():
    q = UnitQueue("llm", max_concurrent=1)
    assert q.max_waiting == DEFAULT_MAX_WAITING == 64


def test_release_is_idempotent():
    q = UnitQueue("llm", max_concurrent=1)
    slot = q.acquire()
    slot.release()
    slot.release()                           # three response paths may all try
    assert {k: q.status()[k] for k in ("in_flight", "waiting", "max_concurrent", "max_waiting")} == {"in_flight": 0, "waiting": 0,
                          "max_concurrent": 1, "max_waiting": 64}


def test_capacity_is_empty_queue_below_the_limit():
    q = UnitQueue("llm", max_concurrent=2)
    assert q.has_capacity() is True
    a, b = q.acquire(), q.acquire()
    assert q.has_capacity() is False         # at the engine's limit
    a.release()
    assert q.has_capacity() is True
    b.release()


def test_a_unit_nobody_asked_for_has_capacity():
    assert Queues().has_capacity("flash_next", 4) is True


# -- through the real proxy, with a stub engine that sleeps -------------------

def _line_up(q, order, *urgencies):
    """Queue one waiter per urgency, in this order; each records itself and leaves."""
    threads = []
    for u in urgencies:
        before = q.status()["waiting"]
        t = threading.Thread(target=lambda u=u: (lambda s: (order.append(u), s.release()))(q.acquire(urgency=u)))
        t.start()
        threads.append(t)
        until = time.monotonic() + 2
        while q.status()["waiting"] != before + 1 and time.monotonic() < until:
            time.sleep(0.005)
        assert q.status()["waiting"] == before + 1
    return threads


def test_the_most_urgent_waiter_goes_first_and_fifo_within_an_urgency():
    q, order = UnitQueue("llm", 1), []
    held = q.acquire()
    threads = _line_up(q, order, "background", "normal", "interactive")
    held.release()
    for t in threads:
        t.join(5)
    assert order == ["interactive", "normal", "background"]


def test_background_leaves_the_last_slot_of_a_batched_unit_free():
    q, order = UnitQueue("llm", 3), []
    held = [q.acquire(urgency="background") for _ in range(2)]
    threads = _line_up(q, order, "background")          # a third waits beside a free slot
    q.acquire(urgency="interactive").release()          # which a person gets at once
    assert order == []
    held[0].release()
    threads[0].join(5)
    assert order == ["background"]
    held[1].release()
    only = UnitQueue("serial", 1)
    only.acquire(urgency="background").release()        # one slot: no spare to keep


def test_engine_queue_receives_the_remaining_wait_and_reports_both_stages(srv, monkeypatch):
    import asyncio
    from fastapi import HTTPException
    monkeypatch.setattr(srv, "_QUEUES", Queues())
    held = srv._QUEUES.acquire("llm_serial", 1, service_s=12)
    body = {"yakgrid_max_wait_s": 15, "yakgrid_urgency": "background"}
    context = {"broker_wait_ms": 9000, "t0_mono": time.monotonic() - 9}
    try:
        with pytest.raises(HTTPException) as refused:
            asyncio.run(srv._queue_admit("llm_serial", body, context))
        assert refused.value.status_code == 429
        assert refused.value.detail["max_wait_s"] == 6
        refused_row = context["queue_receipt"].snapshot()
        assert refused_row["budget_s"] == 6
        assert refused_row["decision"] == "wait_budget_exceeded"
        assert refused_row["release_us"] is None
        # public-tokyo 2026-12-22: 429s without this were retried every 0.15 s for hours.
        wait = refused.value.detail["estimated_wait_s"]
        assert refused.value.headers == {"Retry-After": str(math.ceil(wait - 6))}
    finally:
        held.release()
    slot = asyncio.run(srv._queue_admit("llm_serial", body, context))
    try:
        assert context["queue_ms"] == 9000 + slot.queue_ms
        during = context["queue_receipt"].snapshot()
        assert during["release_us"] is None and during["arrival_us"] >= 9_000_000
    finally:
        slot.release()
    done = context["queue_receipt"].snapshot()
    assert done["decision_us"] >= done["arrival_us"] and done["release_us"] >= done["decision_us"]
    assert during["release_us"] is None and refused_row["release_us"] is None


@pytest.mark.parametrize("wait,budget,expected", [(0.0, 300.0, "1"), (72.2, 10.0, "63"), (9000, 0, "300")])
def test_a_queue_refusal_names_when_to_come_back(srv, wait, budget, expected):
    assert srv._retry_after({"estimated_wait_s": wait, "max_wait_s": budget}) == {"Retry-After": expected}


def test_admission_and_deadline_are_independent_of_the_default_executor():
    """A parked ticket must not make a chip wait outside its own deadline."""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    async def exercise():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        q = UnitQueue("long", 1, max_waiting=2)
        held = q.acquire(service_s=0.001)
        normal = asyncio.create_task(q.acquire_async(max_wait_s=3))
        while q.status()["waiting"] != 1:
            await asyncio.sleep(.005)
        # The normal request used to occupy the only executor thread.
        # The new request remained invisible even beyond its deadline.
        receipt = QueueReceipt(time.monotonic())
        fast = asyncio.create_task(q.acquire_async(urgency="interactive", max_wait_s=.05, receipt=receipt))
        try:
            done, _ = await asyncio.wait([fast], timeout=.5)
            assert fast in done, "expired request still waiting for executor admission"
            with pytest.raises(QueueFull) as expired:
                fast.result()
            assert expired.value.detail["error"] == "queue_deadline_exceeded"
            trace = receipt.snapshot()
            assert trace["decision"] == "queue_deadline_exceeded" and trace["release_us"] is None
            assert trace["decision_us"] - trace["arrival_us"] >= 50_000
            assert trace["ahead"] == 0 and trace["waiting"] == 1
            assert await asyncio.wait_for(loop.run_in_executor(None, lambda: "broker"), .5) == "broker"
            assert q.status()["waiting"] == 1
        finally:
            fast.cancel()
            held.release()
            (await normal).release()
            await asyncio.gather(fast, return_exceptions=True)
        assert q.status()["waiting"] == q.status()["in_flight"] == 0

    asyncio.run(asyncio.wait_for(exercise(), 5))


def test_async_waiters_share_priority_and_capacity_and_withdraw_on_cancellation():
    import asyncio

    async def exercise():
        q = UnitQueue("chips", 1, max_waiting=2)
        held = q.acquire(service_s=.01)
        low = asyncio.create_task(q.acquire_async(urgency="normal", service_s=.01))
        high = asyncio.create_task(q.acquire_async(urgency="interactive", service_s=.01))
        while q.status()["waiting"] != 2:
            await asyncio.sleep(.001)
        with pytest.raises(QueueFull) as full:
            await q.acquire_async(urgency="interactive", max_wait_s=1)
        assert full.value.detail["error"] == "queue_full"
        await asyncio.to_thread(held.release)
        winner = await high
        assert not low.done()
        low.cancel()
        with pytest.raises(asyncio.CancelledError):
            await low
        assert q.status()["waiting"] == 0
        winner.release()
        assert q.status()["in_flight"] == 0

    asyncio.run(asyncio.wait_for(exercise(), 2))


def test_async_background_waiter_is_promoted_even_without_a_release(monkeypatch):
    import asyncio
    import unit_queue
    monkeypatch.setattr(unit_queue, "BACKGROUND_PATIENCE_S", .04)

    async def exercise():
        q = UnitQueue("reserve", 2)
        held = q.acquire(service_s=3)
        started = time.monotonic()
        (await q.acquire_async(urgency="background", max_wait_s=1)).release()
        assert time.monotonic() - started >= .04
        held.release()
        assert q.status()["in_flight"] == 0

    asyncio.run(asyncio.wait_for(exercise(), 2))


def test_background_is_delayed_not_starved(monkeypatch):
    import unit_queue
    monkeypatch.setattr(unit_queue, "BACKGROUND_PATIENCE_S", 0.05)
    q, order = UnitQueue("llm", 1), []
    held = q.acquire()
    threads = _line_up(q, order, "background")
    time.sleep(0.1)
    threads += _line_up(q, order, "normal")
    held.release()
    for t in threads:
        t.join(5)
    assert order == ["background", "normal"]


def test_background_cannot_fill_the_queue_and_an_estimate_counts_only_who_is_ahead():
    q, order = UnitQueue("llm", 1, max_waiting=2), []
    held = q.acquire(service_s=10)
    threads = _line_up(q, order, "background")
    with pytest.raises(QueueFull):
        q.acquire(urgency="background")
    with pytest.raises(QueueFull) as e:
        q.acquire(urgency="interactive", max_wait_s=1)
    assert e.value.detail["estimated_wait_s"] <= 10     # not the background minute behind it
    held.release()
    threads[0].join(5)


def test_a_unit_with_only_its_last_slot_free_is_full_to_background_work():
    q = UnitQueue("llm", 3)
    held = [q.acquire(service_s=45), q.acquire(service_s=85)]
    assert q.has_capacity() and q.has_capacity("interactive")
    assert not q.has_capacity("background")
    with pytest.raises(QueueFull) as e:
        q.acquire(urgency="background", max_wait_s=0)
    assert 43 <= e.value.detail["estimated_wait_s"] <= 45
    offered = q.status()
    assert offered["estimated_wait_s"] == offered["estimated_interactive_wait_s"] == 0
    assert 43 <= offered["estimated_background_wait_s"] <= 45
    held[0].release()
    assert q.has_capacity("background")
    assert q.status()["estimated_background_wait_s"] == 0
    held[1].release()


def test_background_wait_accounts_for_promotion_and_queued_work():
    q, order = UnitQueue("llm", 2), []
    held = q.acquire(service_s=20)
    threads = _line_up(q, order, "background")
    try:
        offered = q.status()
        # The older waiter takes the second slot to free up at 20 s. A new
        # background request can use the reserved slot when it ages to normal.
        assert 59 <= offered["estimated_background_wait_s"] <= 60
        assert offered["estimated_interactive_wait_s"] == offered["estimated_wait_s"] == 0
        assert offered["waiting"] == 1
    finally:
        held.release()
        threads[0].join(5)
    assert order == ["background"]


def test_node_route_prices_the_wait_for_the_callers_urgency(srv, monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setattr(srv, "_QUEUES", Queues())
    monkeypatch.setattr(srv, "_max_concurrent", lambda name: 2)
    held = srv._QUEUES.acquire("llm_serial", 2, service_s=40)
    try:
        with TestClient(srv.app) as client:
            for urgency in ["background", "interactive", "normal"]:
                response = client.post("/yakgrid/route", json={
                    "model": "local", "yakgrid_max_wait_s": 10, "yakgrid_urgency": urgency})
                assert response.status_code == 200, response.text
                offer = next(r["queue_offer"] for r in response.json()["local"] if r["unit"] == "llm_serial")
                assert offer["within_wait_budget"] is (urgency != "background")
                assert offer["estimated_wait_s"] == (pytest.approx(40, abs=2) if urgency == "background" else 0)
    finally:
        held.release()


def test_interactive_wait_excludes_queued_normal_work(srv):
    q, order = UnitQueue("llm", 1), []
    held = q.acquire(service_s=15)
    threads = _line_up(q, order, "normal")
    try:
        queue = q.status()
        view = {"hosts": {"h": {"nodes": [{"inventory": {"queue": queue}}]}}}
        priced = srv._as_seen_by(view, "interactive")
        quote = priced["hosts"]["h"]["nodes"][0]["inventory"]["queue"]
        assert 13 <= quote["estimated_wait_s"] <= 15
        assert 73 <= queue["estimated_wait_s"] <= 75
        assert queue["estimated_background_wait_s"] == queue["estimated_wait_s"]
    finally:
        held.release()
        threads[0].join(5)
    assert order == ["normal"]


def test_background_routing_sees_a_full_unit_where_others_see_room(srv):
    view = {"hosts": {"h": {"nodes": [{"peer": "p", "inventory": {"units": {"u": {
        "queue": {"in_flight": 2, "waiting": 0, "max_concurrent": 3}}}}}]}}}
    from livestack_node.fleet_rank import _saturated
    unit = lambda v: v["hosts"]["h"]["nodes"][0]["inventory"]["units"]["u"]
    assert not _saturated(unit(srv._as_seen_by(view, "normal")))
    assert _saturated(unit(srv._as_seen_by(view, "background")))
    assert unit(view)["queue"]["max_concurrent"] == 3, "the shared view is not changed"


class _Sleepy(BaseHTTPRequestHandler):
    delay = 0.25
    seen = []
    first_gate = None

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200)
        self.end_headers()

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        assert "x-yakgrid-slot-receipt" not in self.headers
        _Sleepy.seen.append(body)
        if _Sleepy.first_gate is not None and len(_Sleepy.seen) == 1:
            assert _Sleepy.first_gate.wait(6), "the test did not release request one"
        time.sleep(_Sleepy.delay)            # an engine at work
        choice = {"message": {"content": "4"}}
        if body.get("logprobs"):
            choice["logprobs"] = {"content": [{"top_logprobs": [
                {"token": "A", "logprob": -0.1}, {"token": "B", "logprob": -2.1}]}]}
        out = json.dumps({"model": body.get("model"), "choices": [choice],
                          "usage": {"prompt_tokens": 3, "completion_tokens": 1}}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    import os
    root = tmp_path_factory.mktemp("queue")
    units = root / "units.json"
    units.write_text(json.dumps([
        {"name": "llm_serial", "model": "m/serial", "port": 8189,
         "footprint_gb": 5, "max_model_len": "2048",
         "extra_args": "--max-num-seqs 1",
         "attributes": {"class": "llm", "params_b": 1}},
    ]))
    os.environ.update({
        "YAKGRID_LLM_UNITS_FILE": str(units),
        "YAKGRID_DEMAND_LOG_AGE_DAYS": "21",
        "YAKGRID_DEMAND_LOG_DIR": str(root / "demand"),
        "YAKGRID_UNIT_COSTS_FILE": str(root / "unit-costs.jsonl"),
    })
    spec = importlib.util.spec_from_file_location("yakgrid_llm_server_queue", HERE)
    module = importlib.util.module_from_spec(spec)
    sys.modules["yakgrid_llm_server_queue"] = module
    try:
        spec.loader.exec_module(module)
    except Exception as e:
        pytest.skip(f"yakgrid-llm server not importable here: {e}")
    return module


@pytest.fixture()
def upstream(srv, monkeypatch):
    _Sleepy.seen = []
    # The application fixture is module-scoped, the measured samples belong
    # to the engine lifetime we start for each scenario.
    monkeypatch.setattr(srv, "_SERVICE_HISTORY", srv.ServiceHistory())
    httpd = HTTPServer(("127.0.0.1", 0), _Sleepy)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    monkeypatch.setattr(srv, "_base_of", lambda name: base)
    monkeypatch.setattr(srv, "_held_elsewhere", lambda name: None)
    monkeypatch.setattr(srv, "_foreign_listener", lambda name: False)
    monkeypatch.setattr(srv.manager, "ensure", lambda *a, **k: None)
    monkeypatch.setattr(srv, "_vllm_up", lambda **k: True)
    monkeypatch.setattr(srv, "admit", lambda *a, **k: {"kind": "llm_serial", "granted": True,
                                                        "device_id": srv.DEVICE_ID_SELF})
    yield base
    httpd.shutdown()


def test_real_launch_capacity_and_the_queue_declaration_agree(srv, monkeypatch):
    raw = {"name": "shared", "model": "model", "engine": "llamacpp",
           "llamacpp_bin": "/example/llama-server", "gguf": "/example/weights",
           "max_model_len": 131072, "extra_args": "--kv-unified --jinja",
           "attributes": {"class": "llm", "max_concurrent": 5}, "short_slots": 2}

    def load(**overrides):
        monkeypatch.setattr(srv, "_UNITS_ENV", json.dumps([{**raw, **overrides}]))
        return srv._unit_specs()[0]

    spec = load()
    argv = srv._engine_for(spec).argv(spec)
    assert argv[argv.index("-np") + 1] == "5" and argv[argv.index("-c") + 1] == "131072"
    assert spec["short_slots"] == 2 and "short_slots" not in spec["attributes"]
    for overrides in [{"short_slots": 5}, {"short_slots": True}, {"short_slots": -1},
                      {"attributes": {"max_concurrent": "5"}},
                      {"extra_args": "--parallel=2"}, {"extra_args": "--kv-unified -np 2"}]:
        with pytest.raises(ValueError, match="short_slots"):
            load(**overrides)


def test_bounded_admission_matches_the_worker_offer_under_load(srv, upstream, monkeypatch):
    from fastapi.testclient import TestClient
    name = "llm_serial"
    monkeypatch.setattr(srv, "_max_concurrent", lambda unit: 5)
    monkeypatch.setattr(srv, "_QUEUES", Queues(reserves={name: 2}))
    held = [srv._QUEUES.acquire(name, 5, service_s=30) for _ in range(3)]
    body = {"model": "local", "messages": [{"role": "user", "content": "check this result"}],
            "max_tokens": 200, "temperature": 0, "chat_template_kwargs": {"enable_thinking": False},
            "yakgrid_max_wait_s": 0, "yakgrid_urgency": "background"}
    try:
        with TestClient(srv.app) as client:
            for changes, expected in [({"max_tokens": 257}, 429), ({"stream": True}, 429), ({}, 200)]:
                ask = {**body, **changes}
                dry = client.post("/yakgrid/route", json=ask)
                assert dry.status_code == 200, dry.text
                offer = dry.json()["local"][0]["queue_offer"]
                assert offer["within_wait_budget"] == (expected == 200)
                assert offer["bounded_text"] == (expected == 200)
                response = client.post("/v1/chat/completions", json=ask)
                assert response.status_code == expected, response.text
                srv.DEMAND.flush()
                receipt = json.loads(Path(srv.DEMAND.path).read_text().splitlines()[-1])
                assert receipt["bounded_text"] is offer["bounded_text"]
                assert receipt["service_price"] == offer["service_price"]
        assert len(_Sleepy.seen) == 1 and _Sleepy.seen[0]["max_tokens"] == 200
        assert srv._QUEUES.status(name, 5)["in_flight"] == 3
    finally:
        for slot in held:
            slot.release()


def test_short_charge_tracks_completed_local_responses(srv, upstream, monkeypatch):
    """Actual proxy, local explanation, engine requests and persisted records."""
    from fastapi.testclient import TestClient
    name = "llm_serial"
    monkeypatch.setattr(srv, "_QUEUES", Queues())
    monkeypatch.setattr(srv, "SPEED", srv.SpeedStats())
    srv.SPEED.observe(name, 4, 0)
    monkeypatch.setattr(_Sleepy, "delay", 0.01)
    body = {"model": "local", "messages": [{"role": "user", "content": "x"}], "max_tokens": 200}

    with TestClient(srv.app) as client:
        def offer(request):
            result = client.post("/yakgrid/route", json=request)
            assert result.status_code == 200, result.text
            return next(u["queue_offer"] for u in result.json()["local"] if u["unit"] == name)

        for _ in range(12):
            response = client.post("/v1/chat/completions", json=body)
            assert response.status_code == 200, response.text
        corrected = offer(body)
        assert 0 < corrected["request_service_s"] < 5
        assert corrected["service_price"]["source"] == "short_duration"
        assert corrected["service_price"]["samples"] == 12
        assert corrected["service_price"]["decode_s"] == 50
        # Reading the offer must not count as another observation.
        assert offer(body)["service_price"] == corrected["service_price"]
        assert offer(dict(body, max_tokens=201))["request_service_s"] == 50.25
        assert offer(dict(body, stream=True))["request_service_s"] == 50

        response = client.post("/v1/chat/completions", json=body)
        assert response.status_code == 200, response.text
        assert len(_Sleepy.seen) == 13
        assert all(x["max_tokens"] == 200 and "service_price" not in x for x in _Sleepy.seen)
        srv.DEMAND.flush()
        row = json.loads(Path(srv.DEMAND.path).read_text().splitlines()[-1])
        assert row["service_price"] == corrected["service_price"]
        assert row["service_price"]["seconds"] == corrected["request_service_s"]
        assert row["queue_ms"] is not None
        held = srv._QUEUES.acquire(name, 1, service_s=1)
        try:
            refused = client.post("/v1/chat/completions", json=dict(body, yakgrid_max_wait_s=0))
            assert refused.status_code == 429
            assert len(_Sleepy.seen) == 13
            assert offer(body)["service_price"]["samples"] == 13
        finally:
            held.release()


def test_classifier_charge_matches_local_offer_and_excludes_ordinary_chat(srv, upstream, monkeypatch):
    from fastapi.testclient import TestClient
    from service_history import ServiceHistory
    name = "llm_serial"
    monkeypatch.setattr(srv, "_SERVICE_HISTORY", ServiceHistory())
    monkeypatch.setattr(srv, "_QUEUES", Queues())
    monkeypatch.setattr(srv, "SPEED", srv.SpeedStats())
    srv.SPEED.observe(name, 1000, 0)
    monkeypatch.setattr(_Sleepy, "delay", 0.015)
    body = {"model": "local", "messages": [{"role": "user", "content": "x"}], "max_tokens": 1}
    headers = {"x-yakgrid-origin": "classifier"}

    with TestClient(srv.app) as client:
        def offer(origin):
            result = client.post("/yakgrid/route", json=body, headers=origin)
            assert result.status_code == 200, result.text
            return next(u["queue_offer"] for u in result.json()["local"] if u["unit"] == name)

        for _ in range(12):
            result = client.post("/v1/chat/completions", json=body, headers=headers)
            assert result.status_code == 200, result.text
        price = offer(headers)["service_price"]
        assert price["source"] == "classifier_duration" and price["samples"] == 12
        assert price["decode_s"] == 0.001 and 0.015 <= price["seconds"] <= 5
        assert offer(headers)["request_service_s"] == price["seconds"]
        # Direct classifier traffic still prices this queue but cannot
        # estimate the much less cacheable single questions sent by a router.
        assert "classifier_service_s" not in srv._fleet_inventory()["units"][name]["llm"]
        assert offer({})["service_price"]["samples"] == 0
        assert offer({})["request_service_s"] == 0.001
        result = client.post("/v1/chat/completions", json=body, headers=headers)
        assert result.status_code == 200, result.text
        assert len(_Sleepy.seen) == 13
        assert all(x["max_tokens"] == 1 and "service_price" not in x for x in _Sleepy.seen)
        srv.DEMAND.flush()
        row = json.loads(Path(srv.DEMAND.path).read_text().splitlines()[-1])
        assert row["service_price"] == price
        assert offer(headers)["service_price"]["samples"] == 13


def test_short_background_checks_can_wait_for_observed_capacity(srv, upstream, monkeypatch):
    """The route estimate, actual admission, HTTP send and audit log can disagree."""
    from fastapi.testclient import TestClient

    name = "llm_serial"
    monkeypatch.setattr(srv, "_QUEUES", Queues())
    monkeypatch.setattr(srv, "_max_concurrent", lambda unit: 3)
    monkeypatch.setattr(srv, "_service_estimate", lambda unit, body: 80 if body["max_tokens"] == 4096 else 3)
    monkeypatch.setattr(_Sleepy, "delay", 0.24)
    job = {"model": "local", "messages": [{"role": "user", "content": "x"}], "max_tokens": 4096}
    short = {**job, "max_tokens": 200, "yakgrid_urgency": "background", "yakgrid_max_wait_s": 2}

    with TestClient(srv.app) as client:
        def send(body):
            return client.post("/v1/chat/completions", json=body)

        def block():
            return [srv._QUEUES.acquire(name, 3, service_s=80) for _ in range(2)]

        for _ in range(19):
            assert send(job).status_code == 200
        held = block()
        try:
            early = send(short)
            assert early.status_code == 429 and early.json()["detail"]["error"] == "wait_budget_exceeded"
            assert len(_Sleepy.seen) == 19
        finally:
            for slot in held:
                slot.release()
        assert send(job).status_code == 200

        held = block()
        try:
            # A bounded output without the input contract has no special admission.
            assert send({**short, "max_tokens": 513}).status_code == 429
            assert len(_Sleepy.seen) == 20
        finally:
            for slot in held:
                slot.release()
        held = block()
        observed = threading.Event()

        def open_capacity():
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline:
                if srv._QUEUES.status(name, 3)["waiting"] == 1:
                    observed.set()
                    held[0].release()
                    return
                time.sleep(0.002)

        worker = threading.Thread(target=open_capacity)
        worker.start()
        try:
            response = send(short)
            assert response.status_code == 200, response.text
            assert observed.is_set()
            assert len(_Sleepy.seen) == 21
        finally:
            for slot in held:
                slot.release()
            worker.join(2)
        assert not worker.is_alive()
    srv.DEMAND.flush()
    rows = [json.loads(line) for line in Path(srv.DEMAND.path).read_text().splitlines()][-4:]
    assert [r["http_status"] for r in rows] == [429, 200, 429, 200]
    assert "background_wait" not in rows[2]["service_price"]
    early, success = (rows[i]["service_price"]["background_wait"] for i in (0, 3))
    assert early["used"] is False and early["observed_s"] is None
    assert success["used"] and success["samples"] == 20
    assert success["estimate_s"] > 2 and 0 < success["observed_s"] <= 1.75
    assert rows[3]["queue_ms"] is not None and srv._QUEUES.status(name, 3)["waiting"] == 0
    early_slot, witness, full, granted = [r["local_queue"] for r in rows]
    assert early_slot["decision"] == full["decision"] == "wait_budget_exceeded"
    assert early_slot["budget_s"] == 2 and early_slot["urgency"] == "background"
    assert early_slot["capacity"] == 3 and early_slot["active"] == 2
    assert early_slot["ahead"] == early_slot["waiting"] == 0
    assert early_slot["arrival_us"] <= early_slot["decision_us"]
    assert early_slot["release_us"] is None
    assert witness["decision"] == "immediate"
    assert witness["estimate_s"] == witness["effective_s"] == 0
    assert witness["arrival_us"] <= witness["decision_us"] < witness["release_us"]
    assert granted["decision"] == "queued"
    assert granted["arrival_us"] < granted["decision_us"] < granted["release_us"]
    assert granted["estimate_s"] == success["estimate_s"]
    assert granted["effective_s"] == success["observed_s"]
    assert granted["release_us"] - granted["decision_us"] >= 200_000
    assert rows[3]["queue_ms"] == pytest.approx((granted["decision_us"] - granted["arrival_us"]) / 1000, abs=1)
    assert "local_queue" not in response.json()


def test_two_requests_share_one_engine_slot_and_one_waits(srv, upstream, monkeypatch):
    from fastapi.testclient import TestClient
    results, told = {}, []
    gate = threading.Event()
    monkeypatch.setattr(_Sleepy, "first_gate", gate)

    def call(i):
        client = TestClient(srv.app)
        r = client.post("/v1/chat/completions",
                        json={"model": "local", "messages": [{"role": "user", "content": "x"}]})
        results[i] = r.status_code
        told.append(int(r.headers["x-arbiter-queue-wait-ms"]))

    ts = [threading.Thread(target=call, args=(i,)) for i in range(2)]
    for t in ts:
        t.start()
    # Client startup can consume the entire simulated service time under
    # load. Start that time only once a real second request is waiting.
    try:
        deadline = time.monotonic() + 5
        while srv._UNITS["llm_serial"].extra_report()["queue"]["waiting"] != 1:
            assert time.monotonic() < deadline, "did not observe a queued request"
            time.sleep(0.01)
    finally:
        gate.set()
        for t in ts:
            t.join(10)
    assert results == {0: 200, 1: 200}
    assert len(_Sleepy.seen) == 2
    srv.DEMAND.flush()
    rows = [json.loads(l) for l in Path(srv.DEMAND.path).read_text().splitlines()]
    waits = [r.get("queue_ms") or 0 for r in rows[-2:]]
    # ONE of them waited behind the other (engine `max_concurrent=1`), and the
    # record says HOW LONG — a saturated unit is visible in its own demand log.
    assert max(waits) > 100
    assert min(told) < 100 < max(told)                # and so does the answer


def test_queue_depth_is_on_the_residence_report(srv, upstream):
    depth = srv._UNITS["llm_serial"].extra_report()["queue"]
    assert {"in_flight", "waiting", "max_concurrent", "max_waiting", "estimated_wait_s", "estimated_service_s"} <= set(depth)
    assert depth["max_concurrent"] == 1


def test_the_overflow_is_a_429_naming_the_queue_state(srv, upstream, monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setattr(srv, "_QUEUES", Queues(max_waiting=1))
    held = srv._QUEUES.acquire("llm_serial", 1)     # the engine is busy
    blocker = threading.Thread(target=lambda: srv._QUEUES.acquire("llm_serial", 1))
    blocker.start()
    deadline = time.time() + 5
    while srv._QUEUES.status("llm_serial", 1)["waiting"] < 1 and time.time() < deadline:
        time.sleep(0.01)                             # one waiter fills the bound
    client = TestClient(srv.app)
    r = client.post("/v1/chat/completions",
                    json={"model": "local", "messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 429
    assert r.json()["detail"]["error"] == "queue_full"
    srv.DEMAND.flush()
    row = json.loads(Path(srv.DEMAND.path).read_text().splitlines()[-1])["local_queue"]
    assert row["decision"] == "queue_full" and row["release_us"] is None
    assert row["ahead"] == row["waiting"] == row["active"] == row["capacity"] == 1
    held.release()
    blocker.join(5)


def test_warm_routed_request_queues_on_resident_batch_slot(srv, upstream, monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setattr(srv, "_QUEUES", Queues())
    monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: {"llm_serial"}))
    def forbidden(*a, **kw):
        raise AssertionError("resident queued request must not ask the planner to load")
    monkeypatch.setattr(srv, "admit", forbidden)
    held = srv._QUEUES.acquire("llm_serial", 1, service_s=0.1)
    results = []
    def call():
        results.append(TestClient(srv.app).post("/v1/chat/completions",
            headers={"x-yakgrid-routed": "router;expect=warm;v=1"},
            json={"model": "local", "yakgrid_max_wait_s": 1,
                  "messages": [{"role": "user", "content": "x"}]}))
    thread = threading.Thread(target=call)
    thread.start()
    try:
        deadline = time.monotonic() + 2
        while not srv._QUEUES.status("llm_serial", 1)["waiting"] and time.monotonic() < deadline:
            time.sleep(0.001)
        assert srv._QUEUES.status("llm_serial", 1)["waiting"] == 1
        assert not results
    finally:
        held.release()
        thread.join(5)
    assert results[0].status_code == 200
    assert len(_Sleepy.seen) == 1
    assert "yakgrid_max_wait_s" not in _Sleepy.seen[0]
    assert srv._QUEUES.status("llm_serial", 1)["in_flight"] == 0
    assert "queue" in srv._fleet_inventory()["units"]["llm_serial"]


def _fleet_node(base, resident, queue=None, load_s=None):
    llm = {"decode_tok_s": {"value": 50.0, "sample_count": 5, "measured_at": time.time(),
                            "ttl_s": 86400.0, "model_revision": "measured:test"}}
    if load_s is not None:
        llm["load_s"] = {**llm["decode_tok_s"], "value": load_s}
    unit = {"llm": llm, **({"queue": queue} if queue else {})}
    return {"peer": f"{base}/livestack", "state": "fresh", "ready": resident, "kinds": ["llm"],
            "detail": "resident" if resident else "no unit resident", "probe_ms": 2.0,
            "units": [{"kind": "llm_serial", "resident": resident,
                       "attributes": {"class": "llm", "params_b": 1}}],
            "inventory": {"units": {"llm_serial": unit}}}


def _priced_self(srv, monkeypatch):
    """A real serving unit has a measured decode rate; without one it is unpriced
    and the old warm-first rule keeps it (by design)."""
    orig = srv._inventory_for
    obs = {"value": 50.0, "sample_count": 5, "measured_at": time.time(), "ttl_s": 86400.0,
           "model_revision": "measured:test"}
    monkeypatch.setattr(srv, "_inventory_for",
                        lambda n: {**orig(n), "llm": {**(orig(n).get("llm") or {}), "decode_tok_s": obs}})


def test_a_full_resident_unit_asks_the_fleet_and_an_idle_copy_wins(srv, upstream, monkeypatch):
    """2026-11-25: a resident unit counted as ready however full it was, so the
    busy node never asked the fleet and every request queued behind it. Full now
    means `saturated`: the request is ranked, and a cold copy that finishes
    sooner (measured load included) is chosen. With a free slot nothing changes."""
    from fastapi.testclient import TestClient
    monkeypatch.setattr(srv, "_QUEUES", Queues())
    monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: {"llm_serial"}))
    monkeypatch.setattr(srv, "FLEET_URL", "http://fleet.test")
    idle = "http://100.64.0.99:8188"
    view = {"generated_at": time.time(), "hosts": {
        "self": {"nodes": [_fleet_node(srv.SELF_BASE, True,
                                       queue={"in_flight": 1, "waiting": 4, "max_concurrent": 1,
                                              "estimated_wait_s": 60.0})]},
        "idle": {"nodes": [_fleet_node(idle, False, load_s=4.0)]}}}
    monkeypatch.setattr(srv, "_fleet_view", lambda url, *a, **k: view)
    _priced_self(srv, monkeypatch)
    body = {"model": "require:class=llm", "max_tokens": 1,
            "messages": [{"role": "user", "content": "x"}]}

    free = TestClient(srv.app).post("/yakgrid/route", json=body).json()
    assert free["fleet"]["decision"] == "not routed"

    held = srv._QUEUES.acquire("llm_serial", 1, service_s=60.0)
    try:
        full = TestClient(srv.app).post("/yakgrid/route", json=body).json()
    finally:
        held.release()
    assert full["fleet"]["trigger"] == "saturated"
    assert full["fleet"]["chosen"] == idle
    assert full["fleet"]["expect"] == "cold"


def test_the_node_ranks_itself_on_its_live_state_not_the_snapshot(srv, upstream, monkeypatch):
    """2026-11-25: right after a restart the broker's row for node-g still said
    nothing was resident while its slots were full, so no finish time could be
    compared and the overflow went by distance. The node overlays its own row."""
    from fastapi.testclient import TestClient
    monkeypatch.setattr(srv, "_QUEUES", Queues())
    monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: {"llm_serial"}))
    monkeypatch.setattr(srv, "FLEET_URL", "http://fleet.test")
    near, far = "http://100.64.0.98:8188", "http://100.64.0.99:8188"
    slow = _fleet_node(near, False, load_s=40.0)
    fast = _fleet_node(far, False, load_s=4.0)
    fast["probe_ms"] = 250.0
    stale_self = _fleet_node(srv.SELF_BASE, False)          # the snapshot: not resident
    view = {"generated_at": time.time(), "hosts": {
        "self": {"nodes": [stale_self]}, "near": {"nodes": [slow]}, "far": {"nodes": [fast]}}}
    monkeypatch.setattr(srv, "_fleet_view", lambda url, *a, **k: view)
    _priced_self(srv, monkeypatch)
    body = {"model": "require:class=llm", "max_tokens": 1,
            "messages": [{"role": "user", "content": "x"}]}
    held = srv._QUEUES.acquire("llm_serial", 1, service_s=60.0)
    waiting = []
    t = threading.Thread(target=lambda: waiting.append(srv._QUEUES.acquire("llm_serial", 1, service_s=60.0)))
    t.start()
    try:
        deadline = time.monotonic() + 2
        while not srv._QUEUES.status("llm_serial", 1)["waiting"] and time.monotonic() < deadline:
            time.sleep(0.001)
        out = TestClient(srv.app).post("/yakgrid/route", json=body).json()
    finally:
        held.release()
        t.join(5)
        for w in waiting:
            w.release()
    assert out["fleet"]["trigger"] == "saturated"
    # Priced: the 4 s load wins over the nearer 40 s one; by distance it would not.
    assert out["fleet"]["chosen"] == far


def test_urgency_reaches_the_queue_from_both_endpoints_and_never_the_engine(srv, upstream, monkeypatch):
    from fastapi.testclient import TestClient
    seen = []
    real = srv._QUEUES.acquire_async

    async def spy(*a, **k):
        seen.append(k.get("urgency"))
        return await real(*a, **k)
    monkeypatch.setattr(srv._QUEUES, "acquire_async", spy)
    client = TestClient(srv.app)
    ask = {"model": "local", "messages": [{"role": "user", "content": "x"}]}
    assert client.post("/v1/chat/completions", json={**ask, "yakgrid_urgency": "background"}).status_code == 200
    assert client.post("/v1/chat/completions", json=ask).status_code == 200
    assert seen == ["background", "normal"]
    assert all("yakgrid_urgency" not in b for b in _Sleepy.seen)
    bad = client.post("/v1/chat/completions", json={**ask, "yakgrid_urgency": "asap"})
    assert bad.status_code == 400 and "interactive" in bad.text

    sent, hosts = [], []

    async def classify(payload, invoke_chat, heads):
        assert "yakgrid_urgency" not in payload
        assert "yakgrid_max_wait_s" not in payload
        if payload.get("two"):
            await invoke_chat({"model": "local"})
        return await invoke_chat({"model": "local"})

    class Client:
        async def post(self, url, json, headers):
            sent.append(json)
            return type("R", (), {"status_code": 200, "json": lambda self: {},
                                  "headers": {"x-arbiter-queue-wait-ms": "40", **({"x-yakgrid-served-by": hosts.pop(0)} if hosts else {})}})()

    async def shared():
        return Client()
    monkeypatch.setattr(srv, "simple_jev_classify", classify)
    monkeypatch.setattr(srv, "_shared_client", shared)
    r = client.post("/v1/classifier", json={"yakgrid_urgency": "interactive"})
    assert r.status_code == 200 and r.headers["x-arbiter-queue-wait-ms"] == "40"
    assert sent == [{"model": "local", "yakgrid_urgency": "interactive"}]
    r = client.post("/v1/classifier", json={"yakgrid_max_wait_s": 2.5})
    assert r.status_code == 200
    assert sent[-1] == {"model": "local", "yakgrid_max_wait_s": 2.5}
    for invalid in (True, -1, "10", 3601, None):
        r = client.post("/v1/classifier", json={"yakgrid_max_wait_s": invalid})
        assert r.status_code == 400 and "yakgrid_max_wait_s" in r.text
    assert len(sent) == 2
    r = client.post("/v1/classifier", json={"yakgrid_max_wait_s": 1, "yakgrid_urgency": "background", "two": True})
    assert r.status_code == 200 and r.headers["x-arbiter-queue-wait-ms"] == "80"
    assert [row["yakgrid_max_wait_s"] for row in sent[-2:]] == [1.0, 0.96]
    assert "x-yakgrid-served-by" not in r.headers
    for given, told in ((["b", "a"], "a, b"), (["a", "a"], "a"), (["a"], None)):   # one unknown: no claim
        hosts[:] = given
        r = client.post("/v1/classifier", json={"yakgrid_max_wait_s": 1, "yakgrid_urgency": "background", "two": True})
        assert r.headers.get("x-yakgrid-served-by") == told
    assert all(row["yakgrid_urgency"] == "background" for row in sent[-2:])


@pytest.mark.parametrize("resident_questions,contract,has_id", [
    (0, "warm;v=1", True), (1, "warm;v=1", True), (2, "warm;v=1", True),
    (2, "warm;v=1", False), (0, "warm;v=9876", True)])
def test_routed_classifier_binds_each_real_chat_to_the_initial_placement(
        srv, upstream, monkeypatch, resident_questions, contract, has_id):
    """A disappearing worker cannot launch a new placement inside Simple Jev."""
    import httpx
    from fastapi.testclient import TestClient

    class Loopback:
        async def post(self, url, **kwargs):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=srv.app)) as client:
                return await client.post(url, **kwargs)

    async def local_chat():
        return Loopback()

    def forbidden(*args, **kwargs):
        raise AssertionError("a warm contract cannot start a new placement")

    monkeypatch.setattr(srv, "_shared_client", local_chat)
    monkeypatch.setattr(srv, "_QUEUES", Queues())
    monkeypatch.setattr(_Sleepy, "delay", 0.01)
    monkeypatch.setattr(type(srv.manager), "resident",
                        property(lambda self: {"llm_serial"} if len(_Sleepy.seen) < resident_questions else set()))
    monkeypatch.setattr(srv, "admit", forbidden)
    monkeypatch.setattr(srv, "_fleet_choose", forbidden)
    reqid = f"classification-{resident_questions}-{contract}"
    question = {"type": "choice", "instructions": "Choose", "criteria": {"a": "inspect", "b": "measure"}}
    with TestClient(srv.app) as client:
        result = client.post("/v1/classifier", headers={
            **({"x-request-id": reqid} if has_id else {}), "x-yakgrid-routed": "entry;expect=" + contract}, json={
            "model": "local", "state": {"message": "Check the timing."},
            "questions": {"first": question, "second": question},
            "yakgrid_urgency": "interactive", "yakgrid_max_wait_s": 1,
        })
    assert len(_Sleepy.seen) == resident_questions
    if contract.endswith("9876"):
        assert result.status_code == 409 and result.json()["error"] == "route_contract"
        assert result.json()["router_version"] == 9876
    elif resident_questions == 0:
        assert result.status_code == 409 and result.json()["error"] == "route_stale"
        assert result.json()["reason"] == "not_resident"
    elif resident_questions == 1:
        assert result.status_code == 409 and "error" not in result.json()
    else:
        assert result.status_code == 200, result.text
        assert set(result.json()["answers"]) == {"first", "second"}
    srv.DEMAND.flush()
    records = [json.loads(line) for line in Path(srv.DEMAND.path).read_text().splitlines()]
    if not has_id:
        reqid = records[-1]["request_id"]
        assert reqid
    rows = [row for row in records if row.get("request_id") == reqid]
    assert [row["http_status"] for row in rows] == [200] * resident_questions + ([409] if resident_questions < 2 else [])
    assert all(row["routed_by"] == "entry" and row["route"] == "classifier" for row in rows)


def test_only_routed_single_questions_with_usable_answers_price_placement(srv, upstream, monkeypatch):
    """Use the real classifier, worker and chat. Break a reply after its complete 200 slot."""
    import httpx
    from fastapi.testclient import TestClient

    class Loopback:
        invalid = False

        async def post(self, url, **kwargs):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=srv.app)) as client:
                r = await client.post(url, **kwargs)
                assert r.status_code == 200, r.text
                if self.invalid:
                    return httpx.Response(200, json={"choices": []}, headers=r.headers)
                return r

    loop = Loopback()

    async def local_chat():
        return loop

    def placement():
        return srv._fleet_inventory()["units"]["llm_serial"]["llm"].get("classifier_service_s")

    monkeypatch.setattr(srv, "_shared_client", local_chat)
    monkeypatch.setattr(srv, "_QUEUES", Queues())
    monkeypatch.setattr(_Sleepy, "delay", 0.012)
    monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: {"llm_serial"}))
    headers = {"x-request-id": "caller-reused", "x-yakgrid-routed": "entry;expect=warm;v=1"}
    q = {"type": "choice", "instructions": "Choose", "criteria": {"a": "inspect", "b": "measure"}}
    one = {"model": "local", "state": {"message": "Check timing."}, "questions": {"a": q}}
    with TestClient(srv.app) as client:
        for _ in range(11):
            assert client.post("/v1/classifier", headers=headers, json=one).status_code == 200
        many = dict(one, questions={"a": q, "b": q})
        assert client.post("/v1/classifier", headers=headers, json=many).status_code == 200
        assert client.post("/v1/classifier", json=one).status_code == 200
        loop.invalid = True
        assert client.post("/v1/classifier", headers=headers, json=one).status_code == 422
        assert len(_Sleepy.seen) == 15
        assert placement() is None
        loop.invalid = False
        assert client.post("/v1/classifier", headers=headers, json=one).status_code == 200
        evidence = placement()
        assert evidence["sample_count"] == 12 and evidence["cohort"] == "routed_single_classifier"
        assert 0.012 <= evidence["value"] <= 5 and 0 < evidence["ttl_s"] <= 900
        assert len(_Sleepy.seen) == 16
    srv.DEMAND.flush()
    assert "x-yakgrid-slot-receipt" not in Path(srv.DEMAND.path).read_text()


def test_classifier_respects_zero_queue_wait_on_a_busy_unit(srv, upstream, monkeypatch):
    """A busy real chat route must refuse before running an expired ranking."""
    import httpx
    from fastapi.testclient import TestClient

    class LocalNode:
        async def post(self, url, **kwargs):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=srv.app)) as client:
                return await client.post(url, **kwargs)

    async def shared():
        return LocalNode()

    monkeypatch.setattr(srv, "_shared_client", shared)
    monkeypatch.setattr(srv, "_QUEUES", Queues())
    held = srv._QUEUES.acquire("llm_serial", 1)
    watchdog = threading.Timer(2, held.release)
    watchdog.start()
    try:
        response = TestClient(srv.app).post("/v1/classifier", json={
            "model": "local", "yakgrid_urgency": "background", "yakgrid_max_wait_s": 0,
            "state": {"turn": "Build completed"},
            "questions": {"chips": {"type": "choice", "instructions": "Choose a next action",
                                     "criteria": {"a": "inspect build", "b": "inspect logs"}}},
        })
        assert response.status_code == 429, response.text
        assert response.json()["detail"]["error"] == "wait_budget_exceeded"
        assert response.json()["detail"]["max_wait_s"] == 0
        assert response.json()["detail"]["urgency"] == "background"
        assert not _Sleepy.seen
        assert srv._QUEUES.status("llm_serial", 1)["waiting"] == 0
    finally:
        watchdog.cancel()
        held.release()

@pytest.mark.parametrize(("body", "expected"), [
    ('{"detail":{"error":"queue_full","extra":"private"}}', {"error": "queue_full"}),
    ('{"detail":{"error":"queue_deadline_exceeded"}}', {"error": "queue_deadline_exceeded"}),
    ('{"detail":{"error":"account_quota","note":"queue_full"}}', "upstream rate limit"),
    ('{"detail":"wait_budget_exceeded"}', "upstream rate limit"),
    ("queue_deadline_exceeded", "upstream rate limit"),
])
def test_classifier_preserves_only_structured_queue_diagnoses(srv, monkeypatch, body, expected):
    import httpx
    from fastapi.testclient import TestClient

    class LocalNode:
        async def post(self, url, **kwargs):
            return httpx.Response(429, text=body, headers={"Retry-After": "7"})

    async def shared():
        return LocalNode()

    monkeypatch.setattr(srv, "_shared_client", shared)
    with TestClient(srv.app) as client:
        response = client.post("/v1/classifier", json={
            "model": "local", "state": {"turn": "Build completed"},
            "questions": {"chips": {"type": "choice", "instructions": "Choose a next action",
                                     "criteria": {"a": "inspect build", "b": "inspect logs"}}},
        })
        assert response.status_code == 429 and response.headers["retry-after"] == "7"
        assert response.json() == {"detail": expected}


def _collapsed_self(srv, monkeypatch, rate=1.6):
    orig = srv._inventory_for
    obs = {"value": rate, "sample_count": 5, "measured_at": time.time(), "ttl_s": 86400.0,
           "model_revision": "measured:test"}
    monkeypatch.setattr(srv, "_inventory_for",
                        lambda n: {**orig(n), "llm": {**(orig(n).get("llm") or {}), "decode_tok_s": obs}})
    monkeypatch.setattr(srv, "_QUEUES", Queues())
    monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: {"llm_serial"}))
    monkeypatch.setattr(srv, "FLEET_URL", "http://fleet.test")
    monkeypatch.setattr(srv, "FLEET_REMEMBERED_POLL_S", 0.02)


FAST = "http://100.64.0.99:8188"


def _with_fast(srv, ready=True, free=None):
    """This node beside a fast one; `free` bytes on its card (its unit needs 20 GB)."""
    fast = _fleet_node(FAST, ready)
    fast["probe_ms"] = 868.0
    if free is not None:
        fast["device_mem"] = {"free": free}
        fast["units"][0]["footprint"] = {"vram_bytes": 20e9}
    return {"generated_at": time.time(), "hosts": {
        "self": {"nodes": [_fleet_node(srv.SELF_BASE, True)]}, "fast": {"nodes": [fast]}}}


LONG = {"model": "require:class=llm", "max_tokens": 2500, "yakgrid_urgency": "background",
        "messages": [{"role": "user", "content": "x"}]}


def test_a_collapsed_unit_with_a_free_slot_sends_a_long_answer_to_the_fast_node(srv, upstream, monkeypatch):
    """2026-12-23: 1.6 tok/s with a free slot counted as ready, so a 25-minute answer
    stayed here beside a node doing 67 tok/s."""
    from fastapi.testclient import TestClient
    _collapsed_self(srv, monkeypatch)
    monkeypatch.setattr(srv, "_fleet_view", lambda url, *a, **k: _with_fast(srv))
    ask = lambda b: TestClient(srv.app).post("/yakgrid/route", json=b).json()["fleet"]
    assert (ask(LONG)["trigger"], ask(LONG)["chosen"]) == ("slow", FAST)
    assert ask({**LONG, "max_tokens": 4})["decision"] == "not routed"
    _collapsed_self(srv, monkeypatch, rate=50.0)
    assert ask(LONG)["decision"] == "not routed"


def _sent_to_fast(srv, monkeypatch):
    import httpx
    sent = []

    async def send_routed(*, first, body, **k):
        sent.append((first[0], json.loads(body)))
        return httpx.Response(200, headers={"content-type": "application/json"},
                              stream=httpx.ByteStream(b'{"choices": [{"message": {"content": "4"}}]}'),
                              request=httpx.Request("POST", first[0])), first[0]
    monkeypatch.setattr(srv, "_send_routed", send_routed)
    return sent


def test_background_work_waits_for_a_fast_node_that_is_coming_back(srv, upstream, monkeypatch):
    from fastapi.testclient import TestClient
    _collapsed_self(srv, monkeypatch)
    sent, looks = _sent_to_fast(srv, monkeypatch), []

    def view(url, *a, **k):
        looks.append(1)
        return _with_fast(srv, ready=len(looks) > 3, free=1e9 if len(looks) <= 3 else None)
    monkeypatch.setattr(srv, "_fleet_view", view)
    r = TestClient(srv.app).post("/v1/chat/completions", json={**LONG, "yakgrid_max_wait_s": 20})
    assert r.status_code == 200
    assert [t for t, _ in sent] == [FAST] and not _Sleepy.seen
    # The time spent waiting came out of the caller's allowance.
    assert 19 < sent[0][1]["yakgrid_max_wait_s"] < 20


def test_the_wait_for_a_fast_node_is_bounded_and_only_for_background_work(srv, upstream, monkeypatch):
    from fastapi.testclient import TestClient
    _collapsed_self(srv, monkeypatch)
    sent, looks = _sent_to_fast(srv, monkeypatch), []

    def view(url, *a, **k):
        looks.append(1)
        return _with_fast(srv, ready=False, free=1e9)
    monkeypatch.setattr(srv, "_fleet_view", view)
    client = TestClient(srv.app)
    assert client.post("/v1/chat/completions", json={**LONG, "yakgrid_urgency": "normal"}).status_code == 200
    assert len(looks) == 1 and len(_Sleepy.seen) == 1          # someone may be waiting: served at once
    t0 = time.monotonic()
    assert client.post("/v1/chat/completions", json={**LONG, "yakgrid_max_wait_s": 1}).status_code == 200
    assert 0.3 < time.monotonic() - t0 < 3                      # half the allowance, then what there is
    assert len(_Sleepy.seen) == 2 and not sent


def test_a_collapsed_unit_is_named_in_health(srv, upstream, monkeypatch, capsys):
    from fastapi.testclient import TestClient
    monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: {"llm_serial"}))
    monkeypatch.setattr(srv, "_SLOW_SAID", {})
    monkeypatch.setattr(srv.SPEED, "summary", lambda n: {"decode_tok_s": 1.6})
    assert TestClient(srv.app).get("/health").json()["slow_units"] == {"llm_serial": 1.6}
    srv._say_slow(), srv._say_slow()
    assert capsys.readouterr().out.count("FAULT slow_unit") == 1
    monkeypatch.setattr(srv.SPEED, "summary", lambda n: {"decode_tok_s": 60.0})
    assert TestClient(srv.app).get("/health").json()["slow_units"] == {}
