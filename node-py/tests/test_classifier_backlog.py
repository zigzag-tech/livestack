"""Two requests with no response headers can outlive the queue's last forecast."""
import copy
import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from test_harmony_router_own_sends import (
    T, OwnSends, _Clock, _Rows, _SlowNode, _classifier_evidence, _queue, _row, _view,
    fleet_route, router,
)
from livestack_node.placement_default import default_v1, problem_from_fleet


def _worker(base, t, full=True, price=0.6):
    node = _classifier_evidence(
        _row(base, at=t, in_flight=2 if full else 0, wait_s=1.0 if full else 0.0), t, price)
    node["device_id"] = "card"
    return node


def _place(view, now, **kw):
    args = {"expected_tokens": 1, "single_classifier": True, **kw}
    return problem_from_fleet(
        view, "llm", vantage="direct", require={"class": "llm"}, prefer=[],
        regions=[], now=now, max_wait_s=30, **args)


def test_two_unanswered_requests_affect_the_next_placement_only_while_open(router, monkeypatch):  # noqa: F811
    from fastapi.testclient import TestClient

    busy, other = _SlowNode(), _SlowNode()
    other.hold.set()
    clock = _Clock()
    end = time.time()
    clock.now = end - 30
    view = _view(_worker(busy.base, clock.now - 1, full=False))
    log = _Rows()
    monkeypatch.setattr(router, "FLEET_URL", "http://fleet.invalid:8801")
    monkeypatch.setattr(fleet_route, "fleet_view", lambda *a, **k: view)
    monkeypatch.setattr(router, "ROUTES", log)
    monkeypatch.setattr(router, "_PRINCIPALS", None)
    monkeypatch.setattr(router, "OWN", OwnSends(clock))
    body = {"model": "require:class=llm", "state": {"message": "A task."},
            "questions": {"a": {"type": "choice", "criteria": {"a": "Inspect", "b": "Test"}}},
            "harmony_max_wait_s": 30, "harmony_urgency": "interactive"}
    try:
        with TestClient(router.app) as client, ThreadPoolExecutor(3) as pool:
            pending = []
            try:
                for count in (1, 2):
                    pending.append(pool.submit(client.post, "/v1/classifier", json=body))
                    deadline = time.monotonic() + 4
                    while busy.got < count and time.monotonic() < deadline:
                        time.sleep(0.01)
                    assert busy.got == count
                    clock.now += 10
                # The new sample counts BOTH sends. The correction in slots is zero.
                clock.now = end
                view = _view(_worker(busy.base, end - 1), _worker(other.base, end - 1, False, 5.0))
                original = copy.deepcopy(view)
                third = pool.submit(client.post, "/v1/classifier", json=body)
                deadline = time.monotonic() + 4
                while busy.got + other.got < 3 and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert (busy.got, other.got) == (2, 1)
                assert third.result(timeout=4).status_code == 200
                rec = log.rows[-1]["fleet_route"]
                assert rec["chosen"] == other.base
                quoted = rec["targets"][1]
                assert quoted["finish_s"] == quoted["classifier_overlap_s"] == 20.0
                assert quoted["estimated_wait_s"] == 1.0
                assert quoted["estimated_service_s"] == 0.6
                assert view == original
            finally:
                busy.hold.set()
            assert all(f.result(timeout=5).status_code == 200 for f in pending)
            # A later sample still shows a full worker, now with other calls.
            clock.now += 1
            view = copy.deepcopy(original)
            view["hosts"]["h0"]["nodes"][0]["load"]["measured_at"] = end + 0.5
            assert client.post("/v1/classifier", json=body).status_code == 200
            assert log.rows[-1]["fleet_route"]["chosen"] == busy.base
            assert all("classifier_overlap_s" not in t for t in log.rows[-1]["fleet_route"]["targets"])
    finally:
        for node in (busy, other):
            node.srv.shutdown()
            node.srv.server_close()


# Only a controlled clock can place a send on an exact sample, receipt or
# expiry boundary. Run the production placement builder and JSON replay.
def _active(second=120, *, seconds=120, warm=True, attempts=None, sample=139):
    clock = _Clock()
    own = OwnSends(clock)
    view = _view(_worker(T, 98, False))
    view["hosts"]["h0"]["nodes"][0]["units"].append(
        {"kind": "unloaded", "resident": False, "attributes": {"class": "llm"}})
    one = own.begin(T, 1, 180, single_classifier=True, warm_view=view, attempts=[])
    clock.now = second
    two = own.begin(T, 1, seconds, single_classifier=True, warm_view=view if warm else None,
                    attempts=attempts if attempts is not None else [])
    clock.now = 140
    node = view["hosts"]["h0"]["nodes"][0] = _worker(T, sample)
    node["units"].append({"kind": "unloaded", "resident": False, "attributes": {"class": "llm"}})
    return clock, own, one, two, view, node


def test_quote_replays_without_duplicating_queue_age_or_changing_success_samples():
    clock, own, first, second, view, node = _active()
    untouched = copy.deepcopy(view)
    adjusted = own.correct(view, single_classifier=True)
    assert view == untouched
    assert _queue(adjusted) == _queue(view)
    assert own.correct(view) is view
    p, decision = _place(adjusted, clock.now)
    target = decision["targets"][0]
    assert target["finish_s"] == target["classifier_overlap_s"] == 20
    assert (target["estimated_service_s"], target["classifier_samples"]) == (0.6, 12)
    own.end(first)
    own.end(second)
    replay = default_v1(json.loads(json.dumps(p)))
    assert replay["ranking"][0]["id"] == decision["chosen"]
    assert replay["ranking"][0]["explain"]["classifier_overlap_s"] == 20
    assert own.correct(adjusted, single_classifier=True) == own.correct(view)
    assert "router_classifier_overlap" not in OwnSends(clock).correct(
        adjusted, single_classifier=True)["hosts"]["h0"]["nodes"][0]


@pytest.mark.parametrize("cause", [
    "only_one_slow", "cold", "deadline", "finished", "moved", "refused", "headers",
    "device", "host", "peer", "revision", "ambiguous", "not_ready", "no_clock", "no_device",
    "future_sample", "expired_price", "unknown_revision",
])
def test_discard_unrelated_and_closed_first_attempts(cause):
    attempts = []
    clock, own, _, two, view, n = _active(
        second=135 if cause == "only_one_slow" else 120, warm=cause != "cold",
        seconds=20 if cause == "deadline" else 120, attempts=attempts)
    if cause == "finished":
        own.end(two)
    if cause == "moved":
        own.moved(two, "http://elsewhere")
        own.moved(two, T)
    if cause in ("refused", "headers"):
        attempts.append({"result": "409" if cause == "refused" else "200"})
    if cause == "device":
        n["device_id"] = "replacement"
    if cause == "host":
        view["hosts"]["new"] = view["hosts"].pop("h0")
    if cause == "peer":
        n["peer"] = "http://new/livestack"
    if cause == "not_ready":
        n["ready"] = False
    if cause == "ambiguous":
        n["units"][1]["resident"] = True
    if cause == "no_clock":
        del n["load"]["measured_at"]
    if cause == "future_sample":
        n["load"]["measured_at"] = clock.now + 1
    if cause == "no_device":
        del n["device_id"]
    decode = n["inventory"]["units"]["u"]["llm"]["decode_tok_s"]
    if cause == "revision":
        decode["model_revision"] = "new"
    if cause == "unknown_revision":
        del decode["model_revision"]
    if cause == "expired_price":
        decode.update(measured_at=1, ttl_s=10)
    # An untrusted peer cannot set this fact, including on a zero delta.
    n["router_classifier_overlap"] = {"unit": "u", "seconds": 60}
    result = own.correct(view, single_classifier=True)
    assert "router_classifier_overlap" not in json.dumps(result)
    assert "router_classifier_overlap" in n


def test_age_is_capped_and_only_floors_an_already_priced_saturated_single():
    clock, own, _, _, view, node = _active()
    clock.now = 199
    updated = own.correct(view, single_classifier=True)
    assert _place(updated, clock.now)[1]["targets"][0]["finish_s"] == 60
    for kw in ({"single_classifier": False}, {"expected_tokens": 2}):
        assert _place(updated, clock.now, **kw)[1]["targets"] == _place(view, clock.now, **kw)[1]["targets"]
    q = node["inventory"]["units"]["u"]["queue"]
    for counts in ({"estimated_wait_s": 67}, {"estimated_wait_s": 0, "in_flight": 1}):
        q.update(counts)
        after = own.correct(view, single_classifier=True)
        assert _place(after, clock.now)[1]["targets"] == _place(view, clock.now)[1]["targets"]


def test_missing_recent_service_samples_do_not_erase_a_current_backlog():
    clock, own, _, _, view, node = _active(sample=99)
    unit = node["inventory"]["units"]["u"]
    del unit["llm"]["classifier_service_s"]
    unit["queue"].update(in_flight=0, estimated_wait_s=0)
    node["load"]["in_flight"] = 0
    adjusted = own.correct(view, single_classifier=True)
    assert _queue(adjusted)[:2] == (2, 0)
    _, result = _place(adjusted, clock.now)
    assert result["targets"][0]["classifier_overlap_s"] == 20
    assert "classifier_samples" not in result["targets"][0]


def test_cold_comparison_preserves_measured_load_and_cannot_break_a_requirement():
    clock, own, _, _, view, node = _active()
    alternate = "http://other:8188"
    cold = _worker(alternate, 139, False)
    cold.update(ready=False, detail="no unit resident", device_id="other", probe_ms=20,
                device_mem={"free": 23 << 30, "capacity": 24 << 30})
    cold["units"][0].update(resident=False, footprint={"vram_bytes": 19 << 30}, priority=110)
    metrics = cold["inventory"]["units"]["u"]["llm"]
    metrics["load_s"] = {**metrics["decode_tok_s"], "value": 12.0}
    view["hosts"]["h1"] = {"nodes": [cold]}
    assert _place(view, clock.now)[1]["chosen"] == T
    problem, result = _place(own.correct(view, single_classifier=True), clock.now)
    assert result["chosen"] == alternate
    assert result["targets"][0]["finish_s"] == 12.6
    assert "classifier_overlap_s" not in result["targets"][0]
    assert default_v1(json.loads(json.dumps(problem)))["ranking"][0]["id"] == alternate
    cold["units"][0]["attributes"]["class"] = "different"
    assert _place(own.correct(view, single_classifier=True), clock.now)[1]["chosen"] == T


def test_preferred_unit_cannot_inherit_a_different_residents_age():
    clock, own, _, _, view, node = _active()
    other = copy.deepcopy(node["inventory"]["units"]["u"])
    node["inventory"]["units"]["unloaded"] = other
    other["llm"]["decode_tok_s"]["value"] *= 5
    adjusted = own.correct(view, single_classifier=True)
    _, decision = problem_from_fleet(
        adjusted, "llm", vantage="direct", prefer=[{"metric": "llm.decode_tok_s", "direction": "max"}],
        require={"class": "llm"}, regions=[], expected_tokens=1, single_classifier=True, now=clock.now)
    assert decision["candidates"][0].inventory is other
    assert decision["targets"][0]["finish_s"] == 1.6
    assert "classifier_overlap_s" not in decision["targets"][0]
