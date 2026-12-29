"""Exercise the actual request router over two loopback HTTP admissions."""
import asyncio
import json
import time

import httpx
import pytest

from test_harmony_llm_regional_routing import (  # noqa: F401
    SATURATED, _Target, _chat, _client, _unit_node, node, srv,
)
from test_harmony_router import router  # noqa: F401
from test_harmony_router_cold import ANSWER, BODY, CHUNKS, _ColdNode, cold_fleet  # noqa: F401
import fleet_route


def _delayed_refusal(node, delay):
    class Refusal(node.srv.RequestHandlerClass):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers["content-length"]))
            node.got.append({"raw": raw, "id": self.headers["x-request-id"]})
            time.sleep(delay)
            self._send(503, "application/json", b'{"detail":"admission refused"}')

    node.srv.RequestHandlerClass = Refusal


def _cold_pair(cold_fleet, delay):
    first, second = sorted((_ColdNode(), _ColdNode()), key=lambda n: n.base)
    _delayed_refusal(first, delay)
    client, routes = cold_fleet(first, second)
    return client, routes, first, second


def test_wait_spent_at_the_first_admission_is_not_offered_again(cold_fleet):  # noqa: F811
    client, routes, first, second = _cold_pair(cold_fleet, .15)
    body = {**BODY, "harmony_max_wait_s": 2, "harmony_urgency": "background",
            "metadata": {"harmony_max_wait_s": 30, "text": "点选"}}
    result = client.post("/v1/chat/completions", json=body, headers={"x-request-id": "wait-proof-1"})
    assert result.status_code == 200 and result.content == ANSWER
    assert json.loads(first.got[0]["raw"]) == body
    assert first.got[0]["id"] == "wait-proof-1"
    forwarded = json.loads(second.got[0]["raw"])
    assert 0 < forwarded["harmony_max_wait_s"] <= 1.85
    assert {**forwarded, "harmony_max_wait_s": 2} == body
    assert routes.rows[-1]["fleet_route"]["max_wait_s"] == 2


def test_exhausted_admission_preserves_refusal_without_another_load(cold_fleet):  # noqa: F811
    client, routes, first, second = _cold_pair(cold_fleet, .16)
    result = client.post("/v1/chat/completions", json={**BODY, "harmony_max_wait_s": .1})
    assert result.status_code == 503
    assert len(first.got) == 1 and not second.got and second.loads == 0
    attempts = routes.rows[-1]["fleet_route"]["attempts"]
    assert len(attempts) == 1 and attempts[0]["result"].startswith("unavailable")


@pytest.mark.parametrize("extra", [{}, {"harmony_max_wait_s": 0}])
def test_default_and_immediate_requests_keep_exact_bytes(cold_fleet, extra):  # noqa: F811
    client, _, first, second = _cold_pair(cold_fleet, 0)
    result = client.post("/v1/chat/completions", json={**BODY, **extra})
    assert result.status_code == 200 and result.content == ANSWER
    assert second.got[0]["raw"] == first.got[0]["raw"]


def test_accepted_stream_outlives_wait_without_replay(cold_fleet):  # noqa: F811
    node = _ColdNode(load_s=.15)
    client, _ = cold_fleet(node)
    result = client.post("/v1/chat/completions",
                         json={**BODY, "stream": True, "harmony_max_wait_s": .07})
    assert result.status_code == 200
    assert result.content == b"".join(CHUNKS)
    assert len(node.got) == 1


def test_forwarding_node_keeps_remainder_across_view_refreshes(srv, node, monkeypatch):  # noqa: F811
    # The node has no local unit matching this family. After a refusal the
    # existing remembered-view path reselects a cold receiver.
    target = _Target([("503", {"detail": "admission refused"}), ("200", {"ok": 1})])
    try:
        far = _unit_node(target, "flash_next", {"class": "llm", "family": "qwen"}, resident=False)
        monkeypatch.setattr(srv, "FLEET_URL", "http://fleet.invalid:8801")
        monkeypatch.setattr(srv, "FLEET_REMEMBERED_POLL_S", .18)
        monkeypatch.setattr(srv, "_fleet_view", lambda _: {"generated_at": time.time(),
                                                          "hosts": {"far": {"nodes": [far]}}})
        with _client(srv) as client:
            result = _chat(client, model="require:class=llm,family=qwen", harmony_max_wait_s=4)
        assert result.status_code == 200
        first, again = target.got
        assert first["body"]["harmony_max_wait_s"] == 4
        assert 0 < again["body"]["harmony_max_wait_s"] <= 3.82
        assert first["rid"] == again["rid"]
    finally:
        fleet_route._seen.pop("http://fleet.invalid:8801", None)
        target.close()


@pytest.mark.parametrize("mode", ["saturated", "refusal", "expired", "recheck"])
def test_all_pre_byte_paths_share_wait(mode):
    first = _Target([SATURATED] if mode == "saturated" else [("429", {"error": "queue_full"})])
    spare = _Target([("200", {"ok": 1})])
    attempts = []
    try:
        def choose(tried):
            time.sleep(.12)
            return None, "cold"

        def free(tried):
            time.sleep(.2 if mode == "expired" else .12)
            return spare.base

        async def dispatch():
            # Begin the clock after transport setup so this specifically
            # exercises expiry during a slow choice of a free target.
            async with httpx.AsyncClient(timeout=4, trust_env=False) as client:
                budget = .14 if mode == "expired" else 3
                response, _ = await fleet_route.send_routed(
                    first=(first.base, "warm"), rechoose=choose, router_id="router", request_id="wait-proof",
                    method="POST", path="chat/completions", body=json.dumps(
                        {**BODY, "harmony_max_wait_s": budget}).encode(), headers={}, params={},
                    timeout=4, attempts=attempts, client=client, spare=None if mode == "refusal" else free,
                    wait_until=time.monotonic() + budget)
                try:
                    return response.status_code, json.loads(await response.aread())
                finally:
                    await response.aclose()

        status, body = asyncio.run(dispatch())
        if mode in ("expired", "refusal"):
            assert status == 429 and body == {"error": "queue_full"}
            assert not spare.got and len(attempts) == 1
            assert attempts[0]["result"] == "429"
        else:
            assert status == 200 and len(attempts) == 2
            delivered = first.got[1] if mode == "saturated" else spare.got[0]
            assert 0 < delivered["body"]["harmony_max_wait_s"] <= 2.88
            assert delivered["rid"] == first.got[0]["rid"] == "wait-proof"
    finally:
        first.close()
        spare.close()
