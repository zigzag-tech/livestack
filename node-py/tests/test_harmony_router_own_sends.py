"""A router counts what it has running itself, not only what a node last reported."""
import copy
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "harmony-llm"))
import fleet_route  # noqa: E402
from own_sends import GRACE_S, OwnSends  # noqa: E402
from unit_queue import Slot, UnitQueue, _Ticket  # noqa: E402
from test_harmony_router import _Rows, router  # noqa: E402,F401

T = "http://a:8188"


def _row(base=T, at=100.0, in_flight=0, waiting=0, wait_s=0.0, kinds=("llm",)):
    obs = {"value": 100.0, "sample_count": 9, "measured_at": time.time(), "ttl_s": 86400.0}
    return {"peer": f"{base}/livestack", "state": "fresh", "ready": True, "kinds": list(kinds),
            "region": "na", "detail": "resident",
            "load": {"in_flight": in_flight, "measured_at": at},
            "units": [{"kind": "u", "resident": True, "attributes": {"class": "llm"}}],
            "inventory": {"units": {"u": {"llm": {"decode_tok_s": obs}, "queue": {
                "in_flight": in_flight, "waiting": waiting, "max_concurrent": 2,
                "estimated_wait_s": wait_s, "estimated_service_s": 3.0}}}}}


def _view(*rows):
    return {"generated_at": time.time(), "hosts": {f"h{i}": {"nodes": [r]} for i, r in enumerate(rows)}}


def _queue(view):
    q = view["hosts"]["h0"]["nodes"][0]["inventory"]["units"]["u"]["queue"]
    return q["in_flight"], q["waiting"], q["estimated_wait_s"]


class _Clock:
    now = 100.0

    def __call__(self):
        return self.now


def test_sends_after_the_sample_are_added_and_priced():
    c = _Clock()
    own, view = OwnSends(c), _view(_row(at=100.0))
    before = copy.deepcopy(view)
    c.now = 101.0
    own.begin(T, 400, 300)
    assert _queue(own.correct(view)) == (1, 0, 0.0)
    own.begin(T, 800, 300)
    c.now = 102.0
    out = own.correct(view)
    assert _queue(out) == (2, 0, 3.0)                    # 400 tokens at 100/s, 1 s of it gone
    assert out["hosts"]["h0"]["nodes"][0]["load"]["in_flight"] == 2
    own.begin(T, 800, 300)
    assert _queue(own.correct(view))[:2] == (2, 1)
    assert view == before                                 # the cached view is never edited


def test_a_send_the_sample_saw_is_not_counted_twice_and_an_ended_one_is_taken_off():
    c = _Clock()
    own = OwnSends(c)
    row = own.begin(T, 400, 300)
    view = _view(_row(at=105.0, in_flight=2, wait_s=40.0))
    c.now = 106.0
    assert own.correct(view) is view
    own.end(row)
    assert _queue(own.correct(view)) == (1, 0, 0.0)


def test_a_server_already_full_gets_dearer_with_each_send_and_cheaper_with_each_answer():
    """Live 2026-12-11: three calls in one instant all joined a full server, each seeing the
    0.45 s wait its sample had, and waited 17, 31 and 42 s."""
    c = _Clock()
    own, view = OwnSends(c), _view(_row(at=100.0, in_flight=2, wait_s=0.5))
    c.now = 101.0
    waits = []
    for _ in range(3):
        own.begin(T, 4000, 300)
        waits.append(_queue(own.correct(view))[2])
    assert waits == [20.5, 40.5, 60.5]                    # 4000 tokens at 100/s, over 2 slots
    later = _view(_row(at=102.0, in_flight=2, waiting=3, wait_s=60.0))
    c.now = 103.0
    own.end(own._rows[0])
    assert _queue(own.correct(later)) == (2, 2, 40.0)


@pytest.mark.parametrize("gap_s", [0.0, 1.5])
def test_a_burst_is_priced_as_the_nodes_own_queue_would_price_it(gap_s):
    """The oracle is the node's real estimator, fed the same calls. Live 2026-12-11: seven calls
    in one instant, and the third to the seventh were all priced as if one were ahead."""
    c = _Clock()
    own, view, node = OwnSends(c), _view(_row(at=100.0)), UnitQueue("u", 2)
    for n, tokens in enumerate([4000, 300, 4000, 1000, 4000, 4000, 300]):
        c.now = 101.0 + n * gap_s
        own.begin(T, tokens, 900)
        if len(node._active) < 2:
            slot = Slot(node, 0.0, tokens / 100.0)
            slot.expected_end = c.now + tokens / 100.0
            node._active.append(slot)
        else:
            node._tickets.append(_Ticket(tokens / 100.0, "normal", c.now, c.now + 900, {}))
        in_flight, waiting, wait_s = _queue(own.correct(view))
        assert (in_flight, waiting) == (len(node._active), len(node._tickets))
        # The oracle starts no ticket when a slot frees, so compare while none has.
        if all(s.expected_end > c.now for s in node._active):
            assert wait_s == pytest.approx(node._estimate(c.now), abs=0.01), n


def test_a_caller_that_vanished_stops_counting():
    c = _Clock()
    own = OwnSends(c)
    c.now = 101.0
    own.begin(T, 400, 10)
    view = _view(_row(at=100.0))
    assert _queue(own.correct(view))[0] == 1
    c.now += 10 + GRACE_S
    assert own.correct(view) is view


def test_speech_nodes_and_untimed_samples_are_left_as_reported():
    c = _Clock()
    own = OwnSends(c)
    c.now = 101.0
    own.begin(T, 400, 300)
    for row in (_row(kinds=("polyasr",)), _row(at=None)):
        view = _view(row)
        assert own.correct(view) is view


class _SlowNode:
    def __init__(self):
        self.got, self.hold, outer = 0, threading.Event(), self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("content-length") or 0))
                outer.got += 1
                outer.hold.wait(20)
                out = b'{"choices":[]}'
                self.send_response(200)
                self.send_header("content-length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"


@pytest.mark.parametrize("counts", [True, False])
def test_a_burst_does_not_queue_on_one_server_while_another_is_free(router, monkeypatch, counts):  # noqa: F811
    """Two servers of two slots, a view that says both are free throughout: four
    concurrent calls take two slots each. Trusting the view, all four go to one."""
    nodes = [_SlowNode(), _SlowNode()]
    view = _view(*[_row(n.base, at=time.time()) for n in nodes])
    monkeypatch.setattr(router, "FLEET_URL", "http://fleet.invalid:8801")
    monkeypatch.setattr(fleet_route, "fleet_view", lambda *a, **k: view)
    monkeypatch.setattr(router, "ROUTES", _Rows())
    monkeypatch.setattr(router, "_PRINCIPALS", None)
    own = OwnSends()
    if not counts:
        own.correct = lambda v: v
    monkeypatch.setattr(router, "OWN", own)
    body = {"model": "require:class=llm", "max_tokens": 400, "messages": [{"role": "user", "content": "x"}]}
    from fastapi.testclient import TestClient
    with TestClient(router.app) as client, ThreadPoolExecutor(4) as pool:
        calls = []
        for i in range(4):
            calls.append(pool.submit(client.post, "/v1/chat/completions", content=json.dumps(body)))
            deadline = time.time() + 5
            while sum(n.got for n in nodes) <= i and time.time() < deadline:
                time.sleep(0.01)
        placed = sorted(n.got for n in nodes)
        for n in nodes:
            n.hold.set()
        assert all(c.result().status_code == 200 for c in calls)
    assert placed == ([2, 2] if counts else [0, 4])
    assert all(r["end"] for r in own._rows)               # every slot given back
    for n in nodes:
        n.srv.shutdown()


def test_running_sends_past_their_estimate_still_occupy_the_sample():
    c = _Clock()
    own, sample = OwnSends(c), _view(_row(at=100))
    c.now = 101
    active = [own.begin(T, 200, 300) for _ in range(2)]
    c.now += 80
    assert _queue(own.correct(sample)) == (2, 0, 40)
    assert _queue(sample) == (0, 0, 0)
    # Queued work receives its forecast from the slot it can start on.
    waiting = own.begin(T, 200, 300)
    assert _queue(own.correct(sample)) == (2, 1, 40)
    own.end(waiting)
    own.end(active.pop())
    assert _queue(own.correct(sample)) == (1, 0, 0)
    own.end(active.pop())
    assert _queue(own.correct(sample)) == (0, 0, 0)


def test_held_general_tickets_do_not_hide_real_protected_capacity(router, monkeypatch):  # noqa: F811
    import asyncio
    from livestack_node.fleet_rank import _saturated

    async def exercise():
        q = UnitQueue("u", 5, short_slots=2)
        held = [q.acquire(service_s=30) for _ in range(3)]
        ticket = asyncio.create_task(q.acquire_async(max_wait_s=40, urgency="interactive"))
        try:
            await asyncio.sleep(0)
            a = _row(at=time.time(), in_flight=3, waiting=1)
            a["inventory"]["units"]["u"]["queue"] = q.status()
            snapshot = _view(a)
            monkeypatch.setattr(router, "_view", lambda: snapshot)
            monkeypatch.setattr(router, "OWN", OwnSends())
            request = {"model": "require:class=llm", "max_tokens": 200, "harmony_urgency": "background",
                       "messages": [{"role": "user", "content": "inspect the changed file"}]}

            def offer(body, path="chat/completions"):
                view = router._request_view("llm", body, path)
                return view["hosts"]["h0"]["nodes"][0]["inventory"]["units"]["u"]

            assert not _saturated(offer(request))
            assert offer(request)["queue"]["waiting_total"] == 1
            assert offer(request)["queue"]["estimated_wait_s"] == 0
            assert _saturated(offer(dict(request, stream=True)))
            assert _saturated(offer(dict(request, max_tokens=1024)))
            assert _saturated(offer(request, "completions"))
            assert _queue(snapshot)[:2] == (3, 1)
            assert q.has_capacity("background", short=True)
            assert not q.has_capacity("background")
        finally:
            ticket.cancel()
            with pytest.raises(asyncio.CancelledError):
                await ticket
            for slot in held:
                slot.release()
    asyncio.run(exercise())


def test_classifier_uses_the_same_short_offer_as_its_one_token_chat(router, monkeypatch):  # noqa: F811
    """A short ranking can start while neither queue admits another general background job."""
    import asyncio
    from fastapi.testclient import TestClient
    from bounded_text import bounded_text
    from livestack_node.decisions.simple_jev import classify

    protected, general = _SlowNode(), _SlowNode()
    protected.hold.set()
    general.hold.set()
    a, b = UnitQueue("u", 5, short_slots=2), UnitQueue("u", 3)
    held = [q.acquire(service_s=duration) for q, duration in ((a, 110), (a, 110), (b, 18), (b, 18))]
    try:
        rows = [_row(peer.base, at=time.time(), in_flight=2) for peer in (protected, general)]
        for row, q in zip(rows, (a, b)):
            unit = row["inventory"]["units"]["u"]
            unit["queue"] = q.status()
            unit["llm"]["decode_tok_s"]["model_revision"] = "measured:test"
            assert unit["queue"]["estimated_background_wait_s"] > 10
        snapshot = _view(*rows)
        original = copy.deepcopy(snapshot)
        monkeypatch.setattr(router, "FLEET_URL", "http://fleet.invalid:8801")
        monkeypatch.setattr(fleet_route, "fleet_view", lambda *args, **kw: snapshot)
        monkeypatch.setattr(router, "ROUTES", _Rows())
        monkeypatch.setattr(router, "_PRINCIPALS", None)
        monkeypatch.setattr(router, "OWN", OwnSends())
        q = {"type": "choice", "instructions": "Pick the most useful next action.",
             "criteria": {"inspect": "Inspect parser", "review": "Review the parser test"}}
        body = {"model": "require:class=llm", "state": {"answer": "Parser test paused."},
                "questions": {"chips": q}, "harmony_urgency": "background", "harmony_max_wait_s": 10}
        chats = []

        async def invoke(chat):
            chats.append(chat)
            return {"model": "test", "choices": [{"logprobs": {"content": [{"top_logprobs": [
                {"token": "A", "logprob": -0.1}, {"token": "B", "logprob": -2.1}
            ]}]}}]}

        asyncio.run(classify(body, invoke))
        assert len(chats) == 1 and bounded_text(chats[0])
        assert not a.has_capacity("background") and a.has_capacity("background", short=True)
        assert not b.has_capacity("background", short=True)
        with TestClient(router.app) as client:
            res = client.post("/v1/classifier", json=body)
            assert res.status_code == 200, res.text
            assert (protected.got, general.got) == (1, 0)
            decision = router.ROUTES.rows[-1]["fleet_route"]
            assert decision["expected_tokens"] == 1
            assert decision["targets"][0]["slot_available"]
            assert decision["targets"][0]["estimated_wait_s"] == 0
        assert snapshot == original
    finally:
        for slot in held:
            slot.release()
        for peer in (protected, general):
            peer.srv.shutdown()
            peer.srv.server_close()


def test_classifier_price_checks_the_rendered_utf8_and_shape(router, monkeypatch):  # noqa: F811
    # Direct pricing checks observe malformed input before public validation
    # and prove that oversize or out-of-scope requests never invoke the renderer.
    from livestack_node.decisions.simple_jev import branch_chat
    q = {"type": "choice", "criteria": {"a": "Inspect", "b": "Leave"},
         "instructions": "Choose an action."}
    base = {"model": "require:class=llm", "questions": {"chips": q}, "state": {"answer": ""}}

    def short(body):
        wire = json.dumps(body, ensure_ascii=False).encode()
        return router._short_classifier(body, len(wire))

    chat, _ = branch_chat(base, "chips")
    spare = 8192 - sum(len(m["content"].encode()) for m in chat["messages"])
    full = "看" * (spare // 3) + "x" * (spare % 3)
    assert short({**base, "state": {"answer": full}})
    assert not short({**base, "state": {"answer": full + "x"}})
    assert not short({**base, "questions": {"chips": {**q, "instructions": "x" * 3000}}})
    assert not short({**base, "questions": {"chips": {**q, "type": "invalid"}}})
    assert not short({**base, "questions": {"chips": {**q, "type": []}}})
    assert not short({**base, "questions": {"chips": {**q, "criteria": {}}}})
    assert not short({**base, "questions": {"chips": {**q, "criteria": {"a": "ok"}}}})
    assert not router._short_classifier({**base, "state": chr(0xD800)}, 512)

    def unexpected(*args, **kwargs):
        pytest.fail("the router compiled an unverified branch")

    monkeypatch.setattr(router, "branch_chat", unexpected)
    assert not router._short_classifier(base, 16_385)
    assert not router._short_classifier(base, 0)
    assert not short({**base, "questions": {"first": q, "second": q}})
    assert not short({**base, "questions": None})
    assert not short({**base, "options": {"head": "specialist"}})
    assert not short({**base, "options": {"template": "jemm"}})
    assert not short({**base, "unrecognized": True})
    assert not short({**base, "state": {"evidence": [{"image": {"media_type": "image/png",
                                                                 "b64_json": "QQ=="}}]}})
    assert not short({**base, "state": {"evidence": [{"image": {"media_type": []}}]}})
    assert not short({"questions": {"chips": q}, "messages": [{"role": "user", "content": "review"}]})


def test_interactive_chat_reaches_an_available_peer_when_occupants_are_overdue(router, monkeypatch):  # noqa: F811
    from fastapi.testclient import TestClient

    fast, free = _SlowNode(), _SlowNode()
    fast.hold.set()
    free.hold.set()
    q = UnitQueue("u", 2)
    slots = [q.acquire(service_s=11) for _ in range(2)]
    for slot in slots:
        slot.started -= 90
        slot.expected_end -= 90
    try:
        a = _row(fast.base, at=time.time(), in_flight=2)
        b = _row(free.base, at=time.time())
        for node, rate in ((a, 18.16), (b, 8.27)):
            node["inventory"]["units"]["u"]["llm"]["decode_tok_s"].update(
                value=rate, model_revision="measured:test")
        a["inventory"]["units"]["u"]["queue"] = q.status()
        view = _view(a, b)
        monkeypatch.setattr(router, "FLEET_URL", "http://fleet.invalid:8801")
        monkeypatch.setattr(fleet_route, "fleet_view", lambda *a, **k: view)
        log = _Rows()
        monkeypatch.setattr(router, "ROUTES", log)
        monkeypatch.setattr(router, "_PRINCIPALS", None)
        monkeypatch.setattr(router, "OWN", OwnSends())
        body = {"model": "require:class=llm", "messages": [{"role": "user", "content": "check"}],
                "harmony_urgency": "interactive", "harmony_max_wait_s": 30, "max_tokens": 200}
        with TestClient(router.app) as client:
            def route():
                res = client.post("/v1/chat/completions", json=body)
                assert res.status_code == 200, res.text
                return [t["finish_s"] for t in log.rows[-1]["fleet_route"]["targets"]]

            assert route() == pytest.approx([24.2, 56.0], abs=0.9)
            assert (fast.got, free.got) == (0, 1)
            slots[0].release()
            a["load"]["in_flight"] = 1
            a["inventory"]["units"]["u"]["queue"] = q.status()
            # Flip occupancy as well. Comparisons are priced only while
            # some eligible worker is saturated or speed was requested.
            b["load"]["in_flight"] = 2
            b["inventory"]["units"]["u"]["queue"].update(in_flight=2, estimated_wait_s=2)
            assert route() == pytest.approx([11.0, 26.2], abs=0.9)
            assert (fast.got, free.got) == (1, 1)
    finally:
        for slot in slots:
            slot.release()
        for peer in (fast, free):
            peer.srv.shutdown()
            peer.srv.server_close()


def _classifier_evidence(row, at, seconds, **extra):
    llm = row["inventory"]["units"]["u"]["llm"]
    llm["decode_tok_s"].update(model_revision="measured:fixture", measured_at=at)
    llm["classifier_service_s"] = {"value": seconds, "sample_count": 12, "ttl_s": 900,
                                   "measured_at": at, "cohort": "routed_single_classifier",
                                   "model_revision": "measured:fixture", **extra}
    return row


def test_single_question_uses_prior_service_and_replays_the_same_placement(router, monkeypatch):  # noqa: F811
    from fastapi.testclient import TestClient

    full, available = _SlowNode(), _SlowNode()
    full.hold.set()
    available.hold.set()
    try:
        start = time.time()
        a = _classifier_evidence(_row(full.base, at=start, in_flight=2, wait_s=1.0), start, 0.6)
        b = _classifier_evidence(_row(available.base, at=start), start, 5.0)
        view = _view(a, b)
        saved = copy.deepcopy(view)
        monkeypatch.setattr(router, "FLEET_URL", "http://fleet.invalid:8801")
        monkeypatch.setattr(fleet_route, "fleet_view", lambda *a, **k: view)
        log = _Rows()
        monkeypatch.setattr(router, "ROUTES", log)
        monkeypatch.setattr(router, "_PRINCIPALS", None)
        monkeypatch.setattr(router, "OWN", OwnSends())
        choice = {"type": "choice", "criteria": {"a": "Inspect", "b": "Test"}}
        body = {"model": "require:class=llm", "state": {"message": "A task."}, "questions": {"a": choice},
                "harmony_max_wait_s": 30, "harmony_urgency": "interactive"}
        with TestClient(router.app) as client:
            def post(path, data):
                result = client.post("/v1/" + path, json=data)
                assert result.status_code == 200, result.text
                return log.rows[-1]["fleet_route"]

            record = post("classifier", body)
            assert (full.got, available.got) == (1, 0)
            assert record["expected_tokens"] == 1
            assert record["targets"][0]["finish_s"] == 1.6
            assert record["targets"][1]["estimated_service_s"] == 5.0
            assert "classifier" in record["targets"][0]["reason"]
            assert record["targets"][0]["classifier_samples"] == 12
            assert post("classifier", {**body, "harmony_max_wait_s": 0})["chosen"] == available.base
            for path, change in [("classifier", {"questions": {"a": choice, "b": choice}}),
                                 ("chat/completions", {"max_tokens": 1})]:
                rec = post(path, {**body, **change})
                assert rec["chosen"] == available.base
                assert all("classifier_samples" not in t for t in rec["targets"])
            assert view == saved

            # In a rolling upgrade the otherwise slow peer still publishes
            # pooled one-token observations from direct and routed traffic.
            _classifier_evidence(b, start, 5.0, cohort="single_classifier")
            mixed = post("classifier", body)
            assert mixed["chosen"] == available.base
            assert "classifier_samples" not in mixed["targets"][0]
            assert mixed["targets"][1]["classifier_samples"] == 12
    finally:
        for node in (full, available):
            node.srv.shutdown()
            node.srv.server_close()


# Controlling the clock and exact in-flight set at a sample boundary is
# essential. A live queue cannot guarantee either condition.
def test_unobserved_classifier_sends_cost_their_measured_service_only():
    clock = _Clock()
    own = OwnSends(clock)
    view = _view(_classifier_evidence(_row(), clock.now, 3))
    clock.now += 1
    own.begin(T, 1, 100, single_classifier=True)
    own.begin(T, 1, 100, single_classifier=True)
    clock.now += 1
    assert _queue(own.correct(view)) == (2, 0, 2.0)
    assert _queue(view) == (0, 0, 0.0)
    old = _view(_classifier_evidence(_row(), clock.now - 2, 3, cohort="single_classifier"))
    # The same pending sends are already one second old. Without an
    # eligible sample the ordinary overdue-slot charge still applies.
    unmeasured = _view(_row(at=clock.now - 2))
    assert _queue(own.correct(old)) == _queue(own.correct(unmeasured)) == (2, 0, 0.5)
    other = OwnSends(clock)
    other.begin(T, 1, 100)
    other.begin(T, 1, 100)
    assert _queue(other.correct(view)) == (2, 0, 0.01)


# Only a direct price can cover corrupt or exactly expiring observations.
@pytest.mark.parametrize("change", [{"sample_count": 11}, {"sample_count": "12"}, {"sample_count": 97},
                                     {"value": True}, {"value": 5.1}, {"value": float("inf")},
                                     {"measured_at": 1001}, {"measured_at": 100}, {"ttl_s": 901},
                                     {"model_revision": "other"}, {"cohort": "stream"},
                                     {"cohort": "single_classifier"}, {"cohort": None}])
def test_bad_duration_never_changes_a_classifier_price(change):
    from livestack_node.fleet_rank import finish_estimate

    row = _classifier_evidence(_row(), 1000, 4)
    unit = row["inventory"]["units"]["u"]
    unit["llm"]["classifier_service_s"].update(change)
    ordinary = finish_estimate(unit, 1, False, 1000)
    assert ordinary["estimated_service_s"] == 0
    assert finish_estimate(unit, 1, False, 1000, single_classifier=True) == ordinary


# A worker can finish in less than half the route display's 100 ms tick.
# Preserve those seconds in queue corrections, and charge first-token and
# queue costs exactly once. Clocks are fixed for these boundary checks.
def test_single_service_is_separate_from_queue_load_and_decode():
    from livestack_node.fleet_rank import finish_estimate

    row = _classifier_evidence(_row(wait_s=2.0), 1000, 0.041)
    unit = row["inventory"]["units"]["u"]
    timing = unit["llm"]["classifier_service_s"]
    llm = unit["llm"]
    llm["first_token_ms"] = {**llm["decode_tok_s"], "value": 10}
    llm["load_s"] = {**llm["decode_tok_s"], "value": 9}
    price = finish_estimate(unit, 1, True, 1000, single_classifier=True)
    assert price["estimated_service_s"] == 0.041
    assert price["estimated_wait_s"] == 2 and price["load_s"] == 9
    timing["value"] = 4
    assert finish_estimate(unit, 1, True, 1000, single_classifier=True)["finish_s"] == 15
    assert finish_estimate(unit, 2, True, 1000, single_classifier=True)["finish_s"] == 11
    timing["value"] = 0.04
    assert "classifier_samples" not in finish_estimate(unit, 1, False, 1000, single_classifier=True)
    del llm["decode_tok_s"]
    assert finish_estimate(unit, 1, False, 1000, single_classifier=True) is None


# Ledger reconstruction can straddle the exact boundary of a measurement.
# A controlled clock makes that boundary observable without a wall-clock race.
def test_single_classification_replays_the_same_observation_at_expiry(monkeypatch):
    from types import SimpleNamespace
    from livestack_node import fleet_rank, placement, placement_default

    a = _classifier_evidence(_row(T, 999, in_flight=2, wait_s=1.0), 101, 0.6)
    b = _classifier_evidence(_row("http://b:8188", 999), 101, 5.0)
    monkeypatch.setattr(fleet_rank, "time", SimpleNamespace(time=lambda: 1000.99))
    monkeypatch.setattr(placement, "time", SimpleNamespace(time=lambda: 1001.01))
    problem, observed = placement_default.problem_from_fleet(
        _view(a, b), "llm", vantage="direct", require={"class": "llm"}, prefer=[],
        regions=[], expected_tokens=1, single_classifier=True)
    replay = placement_default.default_v1(problem)
    assert observed["chosen"] == T
    assert replay["ranking"][0]["id"] == observed["chosen"]
    assert problem["ts"] == observed["generated_at"]
    assert replay["ranking"][0]["explain"]["classifier_samples"] == 12
    assert replay["ranking"][0]["explain"]["estimated_service_s"] == 0.6


@pytest.mark.parametrize("bad", [{"measured_at": -(10 ** 400)}, {"measured_at": float("nan")},
                                 {"sample_count": True}, {"model_revision": None}, {"model_revision": ""}])
def test_missing_or_corrupt_classifier_observations_do_not_price(bad):
    from livestack_node.fleet_rank import finish_estimate

    unit = _classifier_evidence(_row(), 1000, 4, **bad)["inventory"]["units"]["u"]
    if "model_revision" in bad:
        unit["llm"]["decode_tok_s"].update(bad)
    assert finish_estimate(unit, 1, False, 1000.0, single_classifier=True) == finish_estimate(
        unit, 1, False, 1000.0)


def test_classifier_is_priced_per_question_when_the_faster_server_is_full(router, monkeypatch):  # noqa: F811
    """One decision can use an idle slot sooner. A long answer benefits from the fast decoder."""
    from fastapi.testclient import TestClient

    fast, free = _SlowNode(), _SlowNode()
    fast.hold.set()
    free.hold.set()
    try:
        a = _row(fast.base, at=time.time(), in_flight=2, wait_s=3.0)
        b = _row(free.base, at=time.time())
        for node in (a, b):
            node["inventory"]["units"]["u"]["llm"]["decode_tok_s"]["model_revision"] = "measured:test"
        b["inventory"]["units"]["u"]["llm"]["decode_tok_s"]["value"] = 10
        view = _view(a, b)
        original = copy.deepcopy(view)
        monkeypatch.setattr(router, "FLEET_URL", "http://fleet.invalid:8801")
        monkeypatch.setattr(fleet_route, "fleet_view", lambda *a, **k: view)
        log, sends = _Rows(), OwnSends()
        monkeypatch.setattr(router, "ROUTES", log)
        monkeypatch.setattr(router, "_PRINCIPALS", None)
        monkeypatch.setattr(router, "OWN", sends)
        question = {"type": "choice", "criteria": {"a": "Inspect the change", "b": "Run its tests"}}
        body = {"model": "require:class=llm", "state": {"message": "Review pending."},
                "questions": {"action": question}, "harmony_urgency": "interactive"}
        with TestClient(router.app) as client:
            for sent, n in enumerate((1, 3), start=1):
                request = {**body, "questions": {str(i): question for i in range(n)}}
                res = client.post("/v1/classifier", json=request)
                assert res.status_code == 200, res.text
                decision = log.rows[-1]["fleet_route"]
                assert decision["expected_tokens"] == n
                assert sends._rows[-1]["tokens"] == n
                assert (fast.got, free.got) == (0, sent)
            for extra, expected in (({}, 512), ({"max_tokens": 400}, 400)):
                res = client.post("/v1/chat/completions", json={**body, **extra})
                assert res.status_code == 200
                assert log.rows[-1]["fleet_route"]["expected_tokens"] == expected
            assert (fast.got, free.got) == (2, 2)
            assert view == original
    finally:
        for peer in (fast, free):
            peer.srv.shutdown()
            peer.srv.server_close()


# Invalid payloads are refused by the real classifier. Only a direct
# check can observe the price used before the refusal.
@pytest.mark.parametrize("questions", [None, [], {}, {str(i): {} for i in range(101)}])
def test_classifier_uses_no_question_count_outside_its_bound(router, questions):  # noqa: F811
    assert router._expected_tokens({"questions": questions}, "classifier") is None
    assert router._expected_tokens({"max_completion_tokens": 26}, "chat/completions") == 26


@pytest.mark.parametrize("wait,rate", [(30, 80), (12, 20)])
def test_router_sends_chat_and_classifier_where_background_can_start(router, monkeypatch, wait, rate):  # noqa: F811
    """The faster worker's only free slot is for a user, not the chip sweep."""
    from fastapi.testclient import TestClient
    fast, free = sorted([_SlowNode(), _SlowNode()], key=lambda n: n.base)
    fast.hold.set()
    free.hold.set()
    try:
        a, b = [_row(n.base, at=time.time(), in_flight=1) for n in (fast, free)]
        for node in (a, b):
            node["inventory"]["units"]["u"]["llm"]["decode_tok_s"]["model_revision"] = "measured:test"
        a["inventory"]["units"]["u"]["queue"]["estimated_background_wait_s"] = wait
        other = b["inventory"]["units"]["u"]
        other["queue"].update(max_concurrent=3, estimated_background_wait_s=0)
        other["llm"]["decode_tok_s"]["value"] = rate
        view = _view(a, b)
        original = copy.deepcopy(view)
        monkeypatch.setattr(router, "FLEET_URL", "http://fleet.invalid:8801")
        monkeypatch.setattr(fleet_route, "fleet_view", lambda *a, **k: view)
        monkeypatch.setattr(router, "ROUTES", _Rows())
        monkeypatch.setattr(router, "_PRINCIPALS", None)
        monkeypatch.setattr(router, "OWN", OwnSends())
        body = {"model": "require:class=llm", "max_tokens": 400, "harmony_urgency": "background",
                "harmony_max_wait_s": 10, "messages": [{"role": "user", "content": "x"}]}
        with TestClient(router.app) as client:
            for urgency, target in [("background", free), ("normal", fast), ("interactive", fast)]:
                r = client.post("/harmony/route", json={**body, "harmony_urgency": urgency})
                assert r.status_code == 200, r.text
                assert r.json()["fleet"]["chosen"] == target.base
                if urgency == "background" and wait == 12:
                    targets = r.json()["fleet"]["targets"]
                    assert targets[0]["estimated_service_s"] == 20
                    assert targets[0]["estimated_wait_s"] == 0 and targets[0]["slot_available"]
                    assert targets[1]["estimated_wait_s"] == 12 and not targets[1]["slot_available"]
                    assert "queue budget" in targets[0]["reason"]
            if wait == 12:
                patient = {**body, "harmony_max_wait_s": 12}
                assert client.post("/harmony/route", json=patient).json()["fleet"]["chosen"] == fast.base
            assert (fast.got, free.got) == (0, 0)
            for path in ("/v1/chat/completions", "/v1/classifier"):
                r = client.post(path, json=body)
                assert r.status_code == 200, r.text
            assert (fast.got, free.got) == (0, 2)
            route = router.ROUTES.rows[-1]["fleet_route"]
            assert route["max_wait_s"] == 10 and route["chosen"] == free.base
            assert client.post("/v1/chat/completions", json={**body, "harmony_urgency": "interactive"}).status_code == 200
            for path in ("/harmony/route", "/v1/chat/completions", "/v1/classifier"):
                assert client.post(path, json={**body, "harmony_urgency": "asap"}).status_code == 400
            assert (fast.got, free.got) == (1, 2)
            # A call sent after sampling occupies the last background lane.
            # The dry run and the actual router both count it exactly once.
            pending = router.OWN.begin(free.base, 4000, 120)
            try:
                patient = {**body, "harmony_max_wait_s": 45}
                assert client.post("/harmony/route", json=patient).json()["fleet"]["chosen"] == fast.base
                assert client.post("/v1/classifier", json=patient).status_code == 200
                assert (fast.got, free.got) == (2, 2)
            finally:
                router.OWN.end(pending)
            assert view == original
    finally:
        for n in (fast, free):
            n.srv.shutdown()
            n.srv.server_close()
