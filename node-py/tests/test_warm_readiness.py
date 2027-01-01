"""A real HTTP readiness check must not hold the language request loop."""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from test_yakgrid_llm_regional_routing import WARM, node, srv  # noqa: F401
from test_yakgrid_reader_disconnect import _listener, _until
from unit_queue import Queues

UNIT = "llm_title"
CHAT = {"model": "require:class=llm,params_b>=20", "yakgrid_max_wait_s": 300,
        "messages": [{"role": "user", "content": "one"}]}


@pytest.fixture
def engine(srv, node, monkeypatch):  # noqa: F811
    """Hold only the first health read. Real requests and queue slots follow."""
    class Engine:
        entered = threading.Event()
        answer = threading.Event()
        expired = threading.Event()
        health = 0
        healthy = True
        sent = []
        residents = {UNIT}

    e = Engine()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, content):
            data = json.dumps(content).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            assert self.path == "/health"
            e.health += 1
            if e.health == 1:
                e.entered.set()
                if not e.answer.wait(1.6):
                    e.expired.set()
            self.reply(200 if e.healthy else 503, {"ready": e.healthy})

        def do_POST(self):
            assert self.path == "/v1/chat/completions"
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            e.sent.append((self.headers["x-request-id"], body["messages"]))
            self.reply(200, {"choices": [{"message": {"role": "assistant", "content": "received"}}]})

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        monkeypatch.setitem(srv.SPECS[UNIT], "port", server.server_port)
        monkeypatch.setattr(type(srv.manager), "resident", property(lambda _: e.residents.copy()))
        monkeypatch.setattr(srv.manager, "evictions", {})
        monkeypatch.setattr(srv, "_SERVED", {})
        monkeypatch.setattr(srv, "_QUEUES", Queues())
        thread = threading.Thread(target=server.serve_forever, args=(.025,), daemon=True)
        thread.start()
        try:
            yield e
        finally:
            e.answer.set()
            server.shutdown()
            thread.join(2)
            assert not thread.is_alive()
    state = srv._QUEUES.status(UNIT, srv._max_concurrent(UNIT))
    assert state["in_flight"] == state["waiting"] == srv._busy() == 0


async def _post(client, base, label):
    return await client.post(base + "/v1/chat/completions", json=CHAT,
                             headers={**WARM, "x-request-id": label})


@pytest.mark.parametrize("leave", [False, True])
def test_concurrent_readiness_keeps_serving_and_owns_no_slot(srv, node, engine, leave):  # noqa: F811
    async def run():
        async with _listener(srv.app) as base, httpx.AsyncClient(timeout=9, trust_env=False) as client:
            first = asyncio.create_task(_post(client, base, "first"))
            second = asyncio.create_task(_post(client, base, "second"))
            try:
                await _until(engine.entered.is_set, "no readiness HTTP request")
                # Even a cheap unrelated reply must finish before the probe.
                assert (await client.get(base + "/unregistered-control")).status_code == 404
                assert not engine.expired.is_set()
                assert not engine.sent and not first.done() and not second.done()
                assert srv._QUEUES.status(UNIT, 1)["in_flight"] == 0
                if leave:
                    first.cancel()
                    await asyncio.gather(first, return_exceptions=True)
                    await _until(lambda: len(node["demand"]) == 1, "missing disconnected reader")
                    assert node["demand"][0]["http_status"] == 499
                    assert not engine.expired.is_set() and not second.done()
            finally:
                engine.answer.set()
                calls = await asyncio.gather(first, second, return_exceptions=True)
            assert calls[1].status_code == 200
            if not leave:
                assert calls[0].status_code == 200
            live = ["second"] if leave else ["first", "second"]
            assert sorted(engine.sent) == [(name, CHAT["messages"]) for name in live]
            assert node["ensure"] == len(live) and node["admit"] == 0
            assert {r["request_id"]: r["http_status"] for r in node["demand"]} == {
                "first": 499 if leave else 200, "second": 200}
            assert len(node["demand"]) == 2 and engine.health == 1
            # A later caller must consult the engine again.
            engine.healthy = False
            later = await _post(client, base, "later")
            assert later.status_code == 409 and later.json()["reason"] == "not_resident"
            assert engine.health == 2 and len(engine.sent) == len(live)

    asyncio.run(run())


def test_last_reader_can_leave_without_a_cached_result(srv, node, engine):  # noqa: F811
    async def run():
        async with _listener(srv.app) as base, httpx.AsyncClient(timeout=9, trust_env=False) as client:
            left = asyncio.create_task(_post(client, base, "leaving"))
            try:
                await _until(engine.entered.is_set, "no health read")
                left.cancel()
                await asyncio.gather(left, return_exceptions=True)
                await _until(lambda: len(node["demand"]) == 1, "departure did not release reader")
                assert node["demand"][0]["http_status"] == 499
                assert not engine.expired.is_set()
                assert not engine.sent and srv._QUEUES.status(UNIT, 1)["in_flight"] == 0
            finally:
                engine.answer.set()
            await _until(lambda: not srv._WARM_READS, "completed probe still owned")
            assert engine.health == 1 and node["ensure"] == 0
            response = await _post(client, base, "next")
            assert response.status_code == 200 and engine.health == 2
            assert engine.sent == [("next", CHAT["messages"])]
            assert node["ensure"] == 1 and node["admit"] == 0

    asyncio.run(run())


@pytest.mark.parametrize("route", [WARM, {"x-yakgrid-routed": "peer;expect=cold;v=1"}, {}],
                         ids=["warm", "cold", "local"])
def test_ensure_never_runs_on_the_event_loop(srv, node, engine, monkeypatch, route):  # noqa: F811
    """An inline manager.ensure froze the node for a whole start. Pin the
    actual executor used by each path, including a resident-only handoff."""
    from concurrent.futures import ThreadPoolExecutor

    observed = []

    def ensure(name):
        observed.append((name, threading.get_ident()))

    async def run():
        engine.answer.set()
        async with _listener(srv.app) as base, httpx.AsyncClient(timeout=9, trust_env=False) as client:
            response = await client.post(base + "/v1/chat/completions", json=CHAT,
                                         headers={**route, "x-request-id": "pool"})
            assert response.status_code == 200

    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(threading.get_ident).result(timeout=3)
        monkeypatch.setattr(srv, "_ENSURE_POOL", pool)
        monkeypatch.setattr(srv.manager, "ensure", ensure)
        asyncio.run(run())
    if route == WARM:
        assert engine.health == 1
    assert observed == [(UNIT, worker)]
    assert node["admit"] == 0 and len(engine.sent) == 1


@pytest.mark.parametrize("loss", ["probe", "queued", "locked"])
def test_a_warm_observation_cannot_admit_a_replacement(srv, node, engine, monkeypatch, loss):  # noqa: F811
    def evict():
        engine.residents.clear()
        srv.manager.evictions[UNIT] = 1

    if loss == "locked":
        # Place an eviction immediately before the locked handoff. Only an
        # injected scheduling edge can place it here deterministically.
        original = srv._gpu_call

        def lose_before_lock(fn):
            evict()
            return original(fn)

        monkeypatch.setattr(srv, "_gpu_call", lose_before_lock)

    async def run():
        async with _listener(srv.app) as base, httpx.AsyncClient(timeout=9, trust_env=False) as client:
            size = srv._max_concurrent(UNIT)
            held = [srv._QUEUES.try_acquire(UNIT, size) for _ in range(size)] if loss == "queued" else []
            request = asyncio.create_task(_post(client, base, loss))
            try:
                await _until(engine.entered.is_set, "missing engine probe")
                if loss == "probe":
                    evict()
                    engine.residents.add(UNIT)
                engine.answer.set()
                if held:
                    await _until(lambda: srv._QUEUES.status(UNIT, size)["waiting"] == 1, "never queued")
                    evict()
            finally:
                engine.answer.set()
                for slot in held:
                    slot.release()
                response = await request
            assert (response.status_code, response.json().get("reason")) == (409, "not_resident")
            assert node["ensure"] == node["admit"] == 0
            assert not engine.sent and srv._SERVED.get(UNIT, 0) == 0
            row, = node["demand"]
            assert (row["http_status"], row["outcome"], row["request_id"]) == (409, "route_stale", loss)

    asyncio.run(run())
