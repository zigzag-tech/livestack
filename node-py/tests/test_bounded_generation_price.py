"""Prove the cohort with a real proxy, then the choice with two HTTP listeners."""
import copy
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from test_harmony_router_own_sends import (
    _row, _view, _SlowNode, _Rows, OwnSends, fleet_route, router,  # noqa: F401
)
from test_unit_queue import srv, upstream, _Sleepy, Queues  # noqa: F401
from service_history import ServiceHistory
from livestack_node.fleet_rank import finish_estimate
from livestack_node.placement_default import default_v1, problem_from_fleet

BODY = {"model": "require:class=llm", "messages": [{"role": "user", "content": "next"}],
        "harmony_max_wait_s": 10, "max_tokens": 200, "temperature": 0}


def test_only_warm_routed_completed_short_calls_contribute(srv, upstream, monkeypatch):  # noqa: F811
    name = "llm_serial"
    monkeypatch.setattr(srv, "_QUEUES", Queues())
    monkeypatch.setattr(srv, "SPEED", srv.SpeedStats())
    monkeypatch.setattr(_Sleepy, "delay", 0.008)
    monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: {name}))
    srv.SPEED.observe(name, 12, 15)
    body = {**BODY, "model": "local"}
    warm = {"x-harmony-routed": "entry;expect=warm;v=1"}

    def timing():
        return srv._fleet_inventory()["units"][name]["llm"].get("bounded_generation_s")

    with TestClient(srv.app) as client:
        def send(data=body, headers=warm, status=200):
            result = client.post("/v1/chat/completions", headers=headers, json=data)
            assert result.status_code == status, result.text

        for _ in range(11):
            send()
        assert timing() is None
        send(headers={})
        send(headers={"x-harmony-routed": "entry;expect=cold;v=1"})
        send({**body, "messages": [{"role": "user", "content": "x" * 8193}]})
        send({**body, "max_tokens": 201})
        send({**body, "stream": True})
        held = srv._QUEUES.acquire(name, 1)
        try:
            send({**body, "harmony_max_wait_s": 0}, status=429)
        finally:
            held.release()
        with monkeypatch.context() as replies:
            def partial_usage(handler):
                handler.rfile.read(int(handler.headers["content-length"]))
                raw = json.dumps(reply).encode()
                handler.send_response(200)
                handler.send_header("content-type", "application/json")
                handler.send_header("content-length", str(len(raw)))
                handler.end_headers()
                handler.wfile.write(raw)
            replies.setattr(_Sleepy, "do_POST", partial_usage)
            choices = [{"message": {"content": "ok"}}]
            for count in (None, 0, 201, True, 1.5, "1"):
                reply = {"choices": choices, "usage": {"completion_tokens": count} if count is not None else {}}
                send()
            for reply in ({"choices": [], "usage": {"completion_tokens": 1}},
                          {"choices": choices, "debug": {"completion_tokens": 2}},
                          {"choices": choices, "padding": "x" * 17000, "usage": {"completion_tokens": 1}}):
                send()
        assert timing() is None
        send()
        result = timing()
        assert result is not None and result["sample_count"] == 12
        assert result["cohort"] == "routed_bounded_200"
        assert 0 < result["value"] < 5
        assert result["model_revision"] == srv._inventory_for(name)["llm"]["decode_tok_s"]["model_revision"]
        srv.DEMAND.flush()
        row = json.loads(Path(srv.DEMAND.path).read_text().splitlines()[-1])
        assert row["bounded_text"] and row["routed_by"] == "entry"
        assert row["service_price"]["limit"] == 200
        assert row["bounded_generation_sample"] is True
        assert "messages" not in row
        assert _Sleepy.seen[-1]["max_tokens"] == 200
        # A reloaded model may have a new measured composition on the same unit.
        monkeypatch.setitem(srv._COMPOSITION, name, "changed-model")
        assert timing() is None


def workers(first, second, now):
    # The busy engine finishes these short replies sooner, despite having
    # a slower maximum-length quote. Its queue still costs one second.
    a = _row(first, at=now - 0.25)
    b = _row(second, at=now - 0.25, in_flight=2, wait_s=1.0)
    for node, rate in ((a, 25), (b, 16)):
        metric = node["inventory"]["units"]["u"]["llm"]["decode_tok_s"]
        metric.update(value=rate, measured_at=now - 5, model_revision="m")
    b["inventory"]["units"]["u"]["llm"]["bounded_generation_s"] = {
        "sample_count": 12, "value": 1.375, "measured_at": now - 5, "ttl_s": 900,
        "model_revision": "m", "cohort": "routed_bounded_200"}
    return _view(a, b)


def test_bounded_request_reaches_the_priced_peer_and_preserves_budget(router, monkeypatch):  # noqa: F811
    a, b = _SlowNode(), _SlowNode()
    a.hold.set()
    b.hold.set()
    view = workers(a.base, b.base, time.time())
    saved = copy.deepcopy(view)
    log = _Rows()
    monkeypatch.setattr(router, "FLEET_URL", "http://fleet.invalid:8801")
    monkeypatch.setattr(fleet_route, "fleet_view", lambda *args, **kwargs: view)
    monkeypatch.setattr(router, "ROUTES", log)
    monkeypatch.setattr(router, "_PRINCIPALS", None)
    monkeypatch.setattr(router, "OWN", OwnSends())
    try:
        with TestClient(router.app) as client:
            def post(changes, path="/v1/chat/completions"):
                result = client.post(path, json={**BODY, **changes})
                assert result.status_code == 200, result.text
                return result.json()["fleet"] if path == "/harmony/route" else log.rows[-1]["fleet_route"]

            rec = post({})
            assert (a.got, b.got) == (0, 1)
            assert rec["bounded_generation"] is True
            assert rec["max_wait_s"] == 10
            winner = rec["targets"][0]
            assert winner["generation_samples"] == 12
            assert winner["estimated_wait_s"] == 1.0
            assert winner["estimated_service_s"] == 1.375
            assert winner["finish_s"] == 2.4
            assert post({}, "/harmony/route")["chosen"] == b.base
            assert post({"harmony_max_wait_s": 0})["chosen"] == a.base
            for change in ({"stream": True}, {"max_tokens": 201},
                           {"messages": [{"role": "user", "content": "x" * 8193}]}):
                ordinary = post(change)
                assert ordinary["chosen"] == a.base
                assert all("generation_samples" not in t for t in ordinary["targets"])
            assert "bounded_generation" not in post({"prompt": "x"}, "/v1/completions")
            assert view == saved
    finally:
        for node in (a, b):
            node.srv.shutdown()
            node.srv.server_close()


def test_default_placement_replays_service_and_keeps_legacy_requests_unchanged():
    now = time.time()
    view = workers("http://a:1234", "http://b:1234", now)
    problem, result = problem_from_fleet(
        view, "llm", vantage="direct", require={"class": "llm"}, prefer=[],
        regions=[], now=now, expected_tokens=200, max_wait_s=10, bounded_generation=True)
    fresh = json.loads(json.dumps(problem))
    chosen = default_v1(fresh)["ranking"][0]
    assert chosen["id"] == "http://b:1234" == result["targets"][0]["target_id"]
    assert chosen["explain"]["generation_samples"] == 12
    assert chosen["explain"]["estimated_service_s"] == 1.375
    del fresh["request"]["bounded_generation"]
    assert default_v1(fresh)["ranking"][0]["id"] == "http://a:1234"
    fresh["request"]["bounded_generation"] = 1
    assert default_v1(fresh)["ranking"][0]["id"] == "http://a:1234"
    _, excluded = problem_from_fleet(
        view, "llm", vantage="direct", require={"class": "llm"}, prefer=[],
        regions=[], now=now, expected_tokens=200, max_wait_s=10, bounded_generation=True,
        exclude=["http://b:1234"])
    assert [t["target_id"] for t in excluded["targets"]] == ["http://a:1234"]


@pytest.mark.parametrize("variant", ["second_resident", "missing_identity", "other_unit", "unknown_resident"])
def test_same_node_cannot_lend_its_price_to_a_different_unit(variant):
    now = time.time()
    view = workers("http://a:1234", "http://b:1234", now)
    node = view["hosts"]["h1"]["nodes"][0]
    if variant == "missing_identity":
        node["inventory"] = node["inventory"]["units"]["u"]
    elif variant == "unknown_resident":
        del node["units"][0]["resident"]
    else:
        node["units"].append({"kind": "v", "resident": True, "attributes": {"class": "llm"}})
        # Only the first unit published timings. It may not be the one chosen by the receiver.
        if variant == "other_unit":
            node["units"][0]["resident"] = False
    problem, result = problem_from_fleet(
        view, "llm", vantage="direct", require={"class": "llm"}, prefer=[],
        regions=[], now=now, expected_tokens=200, max_wait_s=10, bounded_generation=True)
    assert not any("generation_samples" in t for t in result["targets"])
    assert default_v1(problem)["ranking"][0]["id"] == "http://a:1234"


def test_price_is_bound_to_exact_fresh_warm_service():
    # A live clock cannot hold measurements exactly at the decision boundaries.
    now = time.time()
    view = workers("http://a:1234", "http://b:1234", now)
    inv = next(n for h in view["hosts"].values() for n in h["nodes"]
               if "bounded_generation_s" in n["inventory"]["units"]["u"]["llm"])["inventory"]["units"]["u"]
    llm = inv["llm"]
    sample = llm["bounded_generation_s"]
    base = finish_estimate(inv, 200, False, now)
    assert "generation_samples" not in base
    for changes in ({"sample_count": 11}, {"sample_count": 97}, {"sample_count": 12.0},
                    {"measured_at": now - 900}, {"measured_at": now + .001}, {"ttl_s": True},
                    {"ttl_s": 901}, {"ttl_s": 0}, {"measured_at": float("nan")},
                    {"cohort": "routed_single_classifier"}, {"model_revision": "changed"},
                    {"value": True}, {"value": float("inf")}, {"value": float("nan")},
                    {"value": -1}, {"value": 0}, {"value": 6.25}, {"value": "1.5"}):
        llm["bounded_generation_s"] = {**sample, **changes}
        assert finish_estimate(inv, 200, False, now, bounded_generation=True) == base, changes
    llm["bounded_generation_s"] = sample
    for count in (1, 199, 201, 200.0):
        assert finish_estimate(inv, count, False, now, bounded_generation=True) == finish_estimate(inv, count, False, now)
    llm["load_s"] = {**llm["decode_tok_s"], "value": 2}
    cold = finish_estimate(inv, 200, True, now)
    assert cold and finish_estimate(inv, 200, True, now, bounded_generation=True) == cold
    assert finish_estimate(inv, 200, False, now, bounded_generation=True)["generation_samples"] == 12
    speed = llm["decode_tok_s"]
    for change in ({"measured_at": now + 1}, {"measured_at": float("nan")}, {"sample_count": True},
                   {"ttl_s": float("inf")}, {"ttl_s": 5, "measured_at": now - 5}):
        llm["decode_tok_s"] = {**speed, **change}
        assert finish_estimate(inv, 200, False, now, bounded_generation=True) == finish_estimate(inv, 200, False, now)
    del llm["decode_tok_s"]
    assert finish_estimate(inv, 200, False, now, bounded_generation=True) is None


def test_nearest_rank_expiry_and_retention_on_a_controlled_monotonic_clock():
    # Hold the exact cutoffs still, including the oldest input expiring before the newest.
    now = 0
    history = ServiceHistory(clock=lambda: now)

    def record(seconds):
        return history.observe("u", {"limit": 200}, seconds, warm_bounded_tokens=2, revision="m")

    def inspect():
        return history.generation_observation("u", "m", wall=10000 + now)

    assert record(40)
    now = 3000
    for i in range(1, 12):
        assert record(i)
    assert inspect() == {"value": 11, "measured_at": 13000, "ttl_s": 600, "sample_count": 12,
                         "cohort": "routed_bounded_200", "model_revision": "m"}
    assert history.generation_observation("u", "other") is None
    assert history.generation_observation("other", "m") is None
    assert history.classifier_observation("u", "m") is None
    now += 599
    assert inspect()["measured_at"] == 13000
    now += 1
    assert inspect() is None
    for i in range(1, 103):
        assert record(i)
    assert inspect()["sample_count"] == 96 and inspect()["value"] == 93
    now += 900
    assert inspect() is None
    for i in range(100):
        history.observe(str(i), {"limit": 200}, 1, warm_bounded_tokens=1, revision="m")
    assert len(history._groups) == 64
