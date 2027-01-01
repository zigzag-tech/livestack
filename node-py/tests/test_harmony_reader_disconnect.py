"""The same HTTP sockets and ASGI disconnect messages used by the two facades."""
import asyncio
from contextlib import asynccontextmanager
import json
import socket
import time

import httpx
import pytest

from test_yakgrid_llm_regional_routing import _Target, node, srv  # noqa: F401
from test_yakgrid_router import _Rows, router  # noqa: F401
from test_yakgrid_router_own_sends import _row, _view
import fleet_route
from own_sends import OwnSends
from unit_queue import QueueReceipt, Queues


async def _until(ok, what, timeout=8):
    deadline = time.monotonic() + timeout
    while not ok():
        assert time.monotonic() < deadline, what
        await asyncio.sleep(0.02)


@asynccontextmanager
async def _listener(app):
    uvicorn = pytest.importorskip("uvicorn")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error",
                                               timeout_graceful_shutdown=3))
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            await _until(lambda: server.started, "test listener did not start")
            yield "http://127.0.0.1:" + str(sock.getsockname()[1])
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, 6)


@pytest.mark.parametrize("via", ["direct", "router", "classifier", "peer"])
def test_disconnect_withdraws_ticket_before_slot_opens(via, srv, node, router, monkeypatch):  # noqa: F811
    routed = via in ("router", "classifier")
    classification = via == "classifier"
    engine = _Target([("200", {"choices": [{"message": {"content": "ok"}}]})])
    monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: {"llm_title"}))
    monkeypatch.setattr(srv, "_vllm_up", lambda timeout=2.0, name="": True)
    monkeypatch.setattr(srv, "_base_of", lambda name: engine.base)
    monkeypatch.setattr(srv, "_max_concurrent", lambda name: 1)
    queues = Queues()
    monkeypatch.setattr(srv, "_QUEUES", queues)
    monkeypatch.setattr(router, "FLEET_URL", "http://fleet.invalid:8801")
    monkeypatch.setattr(router, "ROUTES", _Rows())
    monkeypatch.setattr(router, "_PRINCIPALS", None)
    monkeypatch.setattr(router, "OWN", OwnSends())
    body = {"model": "require:class=llm", "yakgrid_max_wait_s": 300,
            "max_tokens": 5, "messages": [{"role": "user", "content": "hello"}]}

    async def exercise(base):
        held = queues.acquire("llm_title", 1, service_s=1)
        def waiting():
            return queues.status("llm_title", 1)["waiting"]

        # Wait until the server has read the whole body and admitted the ticket
        # before shutting down the real socket at the caller.
        _, writer = await asyncio.open_connection("127.0.0.1", int(base.rsplit(":", 1)[1]))
        question = {"type": "choice", "instructions": "Choose a next action",
                    "criteria": {"a": "inspect build", "b": "inspect logs"}}
        classifier = {"model": body["model"], "yakgrid_max_wait_s": 300,
                      "state": {"turn": "Build completed"}, "questions": {"chips": question}}
        path = "classifier" if classification else "chat/completions"
        wire = json.dumps(classifier if classification else body).encode()
        headers = {"x-yakgrid-routed": "test;expect=warm;v=1"} if via == "direct" else {}
        h = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        writer.write((f"POST /v1/{path} HTTP/1.1\r\nHost: localhost\r\n"
                      "Content-Type: application/json\r\nX-Request-ID: left\r\n"
                      f"{h}Content-Length: {len(wire)}\r\n\r\n").encode() + wire)
        live = None
        async with httpx.AsyncClient(timeout=25, trust_env=False) as client:
            try:
                await writer.drain()
                await _until(lambda: waiting() == 1, "disconnected control was never admitted")
                live = asyncio.create_task(client.post(base + "/v1/chat/completions",
                            headers={**headers, "x-request-id": "stayed"}, json=body))
                await _until(lambda: waiting() == 2, "second caller failed to queue")
                writer.close()
                await writer.wait_closed()
                await _until(lambda: waiting() == 1, "abandoned ticket still queued behind a held slot", 3)
                assert not live.done() and not engine.got
                assert node["ensure"] == 0
                await _until(lambda: len(node["demand"]) == 1, "missing abandoned demand record")
                departed = node["demand"][0]
                assert (departed["http_status"], departed["outcome"]) == (499, "abandoned")
                assert departed["unit"] == "llm_title"
                assert departed["queue_ms"] > 0
                trace = departed["local_queue"]
                assert trace["decision"] == "withdrawn" and trace["release_us"] is None
                assert trace["arrival_us"] < trace["decision_us"]
                if via == "peer":
                    await _until(lambda: len(node["routes"]) == 1, "missing abandoned peer send")
                    assert node["routes"][0]["http_status"] == 499
                    assert node["routes"][0]["outcome"] == "abandoned"
                    assert srv._busy() == 1
                if routed:
                    await _until(lambda: len(router.ROUTES.rows) == 1, "missing abandoned route")
                    assert router.ROUTES.rows[0]["http_status"] == 499
                    assert router.ROUTES.rows[0]["outcome"] == "abandoned"
                    assert sum(not r["end"] for r in router.OWN._rows) == 1
            finally:
                writer.close()
                held.release()
                if live:
                    reply = await live
            assert reply.status_code == 200 and reply.json()["choices"][0]["message"]["content"] == "ok"
            assert [r["rid"] for r in engine.got] == ["stayed"]
            await _until(lambda: queues.status("llm_title", 1)["in_flight"] == 0,
                         "capacity leaked after the live request")
            assert node["admit"] == 0 and node["ensure"] == 1
            if via == "peer":
                await _until(lambda: srv._busy() == 0, "active peer count leaked")
            if routed:
                assert not router._upstream().is_closed
                assert all(r["end"] for r in router.OWN._rows)

    async def run():
        async with _listener(srv.app) as target:
            if via == "peer":
                # One real facade listener chooses a second listener. Its warm
                # route header commits the latter to serving locally.
                view = _view(_row(target, at=time.time()))
                monkeypatch.setattr(srv, "FLEET_URL", "http://fleet.invalid:8801")
                monkeypatch.setattr(srv, "_fleet_view", lambda url: view)
                monkeypatch.setattr(srv, "_view_with_self", lambda v: v)
                body["yakgrid_prefer"] = [{"metric": "llm.decode_tok_s", "direction": "max"}]
                async with _listener(srv.app) as peer:
                    return await exercise(peer)
            if not routed:
                return await exercise(target)
            monkeypatch.setattr(srv, "NODE_PORT", int(target.rsplit(":", 1)[1]))
            monkeypatch.setattr(srv, "_SHARED_CLIENT", None)
            view = _view(_row(target, at=time.time()))
            monkeypatch.setattr(fleet_route, "fleet_view", lambda *a, **k: view)
            async with _listener(router.app) as proxy:
                try:
                    await exercise(proxy)
                finally:
                    await router._close_upstream()
                    if srv._SHARED_CLIENT is not None:
                        await srv._SHARED_CLIENT.aclose()

    try:
        asyncio.run(run())
    finally:
        engine.close()


def test_slot_granted_during_disconnect_is_released_even_if_parent_is_cancelled():
    # A network peer cannot deterministically arrange the instant between
    # admission and handing the result back to the server.
    async def race(parent_cancel):
        queue = Queues()
        held = queue.acquire("u", 1)
        got_result = asyncio.Event()
        discarded = []

        receipt = QueueReceipt(time.monotonic())
        assert receipt.snapshot() is None

        async def acquire():
            slot = await queue.acquire_async("u", 1, receipt=receipt)
            got_result.set()
            return slot

        async def discard(slot):
            discarded.append(slot)
            slot.release()

        class Reader:
            async def is_disconnected(self):
                held.release()
                await got_result.wait()
                if parent_cancel:
                    asyncio.current_task().cancel()
                    await asyncio.sleep(0)
                return True

        with pytest.raises(asyncio.CancelledError if parent_cancel else fleet_route.CallerGone):
            await asyncio.wait_for(fleet_route.while_connected(Reader(), acquire(), discard), 5)
        assert len(discarded) == 1
        record = receipt.snapshot()
        assert record["decision"] == "queued"
        assert record["arrival_us"] < record["decision_us"] <= record["release_us"]
        discarded[0].release()
        assert receipt.snapshot() == record
        status = queue.status("u", 1)
        assert status["in_flight"] == status["waiting"] == 0

    for parent_cancel in (False, True):
        asyncio.run(race(parent_cancel))
