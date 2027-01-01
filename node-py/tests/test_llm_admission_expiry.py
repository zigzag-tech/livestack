"""Exercise the real host FIFO and cold language facade on private listeners."""
import asyncio
import threading
import time

import httpx
import pytest

from livestack_node import client, hostd
from livestack_node.hostbroker import HostBroker
from test_yakgrid_llm_regional_routing import _client, node, srv  # noqa: F401
from test_yakgrid_reader_disconnect import _listener, _until
from test_yakgrid_router import _Rows, router  # noqa: F401
from test_yakgrid_router_own_sends import _view
from own_sends import OwnSends
import fleet_route

CHAT = {"model": "require:class=llm", "messages": [{"role": "user", "content": "test"}]}
COLD = {"x-yakgrid-routed": "test;expect=cold;v=1", "x-request-id": "admission-deadline"}


def test_only_the_waiter_expires_before_inference(tmp_path, monkeypatch, srv, node, router):  # noqa: F811
    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    monkeypatch.setenv("LIVESTACK_REPLAN_INTERVAL", "0")
    monkeypatch.setenv("LIVESTACK_STARTUP_GRACE_S", "0")
    monkeypatch.setattr(hostd, "ADMIT_WAIT_POLL_S", .01)
    broker = HostBroker(devices=[], peers=[])
    original = broker.plan_and_apply
    planning = threading.Event()
    finish = threading.Event()
    jobs, replies = [], []

    def hold_head(requests, *args, **kwargs):
        # Hold a real planner call after the older request takes its place.
        # It can run normally as soon as the younger waiter's result is known.
        jobs.extend(r.id for r in requests)
        if requests[0].id == "prior":
            planning.set()
            assert finish.wait(10)
        return original(requests, *args, **kwargs)

    monkeypatch.setattr(broker, "plan_and_apply", hold_head)

    async def run():
        async with _listener(hostd.build_app(broker)) as base, _listener(srv.app) as service:
            def through_host(*args, **kwargs):
                response = client.admit(*args, **kwargs, brokers=[base])
                replies.append(response)
                return response

            monkeypatch.setattr(srv, "admit", through_host)
            offer = {"peer": service + "/livestack", "state": "fresh", "ready": False,
                     "kinds": ["llm"], "region": "na", "detail": "no unit resident",
                     "units": [{"kind": "llm_title", "resident": False,
                                "attributes": {"class": "llm", "params_b": 27}}]}
            monkeypatch.setattr(router, "FLEET_URL", "http://fleet.invalid:8801")
            monkeypatch.setattr(router, "ROUTES", _Rows())
            monkeypatch.setattr(router, "OWN", OwnSends())
            monkeypatch.setattr(router, "_PRINCIPALS", None)
            monkeypatch.setattr(fleet_route, "fleet_view", lambda *a, **kw: _view(offer))
            async with _listener(router.app) as proxy, httpx.AsyncClient(timeout=12) as conn:
                leader = asyncio.create_task(conn.post(base + "/admit", json={
                    "id": "prior", "owner": "fixture", "requires": {"class": "llm"}, "wait_s": .05,
                }))
                try:
                    await _until(planning.is_set, "first request never reached the planner")
                    reply = await conn.post(proxy + "/v1/chat/completions",
                                            headers={"x-request-id": COLD["x-request-id"]},
                                            json={**CHAT, "yakgrid_max_wait_s": .18})
                finally:
                    finish.set()
                    first = await leader
                    await router._close_upstream()
                assert first.status_code == 200
                assert not first.json()["granted"]
                assert first.json().get("queue_error") is None
                assert first.json().get("defer_reason"), "the planner's answer must survive"
                assert jobs == ["prior"]
                assert len(replies) == 1
                denial = replies[0]
                assert denial["granted"] is False and denial["device_id"] is None
                assert denial["request_id"] and denial["request_id"] != "prior"
                assert "waiting behind" in denial["reason"]
                assert reply.status_code == 429
                assert denial["queue_error"] == "queue_deadline_exceeded"
                assert reply.json() == {"detail": {"error": "queue_deadline_exceeded"}}
                assert reply.headers["retry-after"] == "1"
                route, = router.ROUTES.rows
                assert route["request_id"] == COLD["x-request-id"]
                assert route["http_status"] == 429
                attempt, = route["fleet_route"]["attempts"]
                assert (attempt["expect"], attempt["result"]) == ("cold", "429")
                assert node["ensure"] == 0
                demand, = node["demand"]
                assert demand["request_id"] == COLD["x-request-id"]
                assert (demand["http_status"], demand["outcome"]) == (429, "refused")
                assert demand["local_queue"] is None and demand["completion_tokens"] is None

    asyncio.run(run())


@pytest.mark.parametrize("case", ["legacy", "early", "degraded", "named", "contradictory",
                                  "ordinary", "implicit", "immediate", "different", "grant",
                                  "plan", "no_id", "mismatched_wait", "capped", "blank_id", "blank_reason"])
def test_neither_timing_nor_words_prove_a_queue_deadline(monkeypatch, srv, node, case):  # noqa: F811
    # Only a boundary injection can exercise malformed or older broker replies.
    reply = {"granted": False, "device_id": None, "plan": {}, "defer_reason": None,
             "reason": "still waiting behind earlier requests for the same requirement or for the device",
             "request_id": "refusal", "queue_error": "queue_deadline_exceeded"}
    if case == "legacy":
        del reply["queue_error"]
    if case == "degraded":
        reply["degraded"] = "offline"
    if case == "named":
        reply["kind"] = "llm_title"
    if case == "contradictory":
        reply["device_id"] = "gpu0"
    if case == "ordinary":
        reply["defer_reason"] = "no unit satisfies"
    if case == "different":
        reply["queue_error"] = "unknown"
    if case == "grant":
        reply["granted"] = True
    if case == "plan":
        reply["plan"] = {"actions": 1}
    if case == "no_id":
        del reply["request_id"]
    if case == "mismatched_wait":
        reply["retry_after_s"] = 1

    if case == "blank_id":
        reply["request_id"] = " "
    if case == "blank_reason":
        reply["reason"] = "\t"
    if case == "capped":
        monkeypatch.setattr(srv, "ADMIT_TIMEOUT", 30.02)

    def denial(*args, **kwargs):
        if case not in ("early", "implicit", "immediate"):
            time.sleep(.04)
        return reply

    monkeypatch.setattr(srv, "admit", denial)
    body = {**CHAT, "yakgrid_max_wait_s": 3 if case in ("early", "capped") else .02}
    if case == "implicit":
        del body["yakgrid_max_wait_s"]
    if case == "immediate":
        body["yakgrid_max_wait_s"] = 0
    response = _client(srv).post("/v1/chat/completions", headers=COLD, json=body)
    assert response.status_code == 503
    assert node["ensure"] == 0
    assert node["demand"][-1]["http_status"] == 503
