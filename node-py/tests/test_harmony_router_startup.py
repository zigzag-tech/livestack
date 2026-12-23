"""Initial discovery over a real loopback HTTP connection, including lifespan."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import threading
import time

from fastapi.testclient import TestClient
import httpx
import pytest


@pytest.fixture
def router(monkeypatch):
    here = Path(__file__).resolve().parents[1] / "examples" / "harmony-llm"
    monkeypatch.syspath_prepend(str(here))
    spec = importlib.util.spec_from_file_location("router_startup_test", here / "router.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    module.HEALTH_KIND = ""
    module.REGION = ""
    module._PRINCIPALS = None
    module.PUBLIC_ALL = False
    module.VIEW_REFRESH_S = 60
    return module


@pytest.fixture
def broker(router):
    started, release = threading.Event(), threading.Event()

    class Broker(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            assert self.path == "/fleet"
            self.server.calls += 1
            started.set()
            assert release.wait(8)
            body = json.dumps(self.server.view).encode()
            self.send_response(self.server.code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            assert self.path == "/v1/chat/completions"
            payload = self.rfile.read(int(self.headers["Content-Length"]))
            self.server.sent.append(json.loads(payload)["model"])
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"choices":[{"message":{"content":"ok"}}]}')

    with ThreadingHTTPServer(("127.0.0.1", 0), Broker) as server:
        server.view, server.sent = {"hosts": {}}, []
        server.calls, server.code = 0, 200
        server.started, server.release = started, release
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        router.FLEET_URL = f"http://127.0.0.1:{server.server_port}"
        try:
            yield server
        finally:
            release.set()
            server.shutdown()
            thread.join(3)


def test_no_premature_readiness_and_no_public_details(router, broker):
    with TestClient(router.app) as client:
        assert broker.started.wait(3)
        try:
            response = client.get("/health")
            assert response.status_code == 503
            assert response.json()["status"] == "no_fleet_view"
            router.PUBLIC_ALL = True
            public = client.get("/health")
            assert public.status_code == 503
            assert public.json() == {"error": "unavailable"}
        finally:
            broker.release.set()
        assert client.get("/v1/models").status_code == 200
        assert client.get("/health").status_code == 200
    assert broker.calls == 1
    until = time.monotonic() + 2
    while router.FLEET_URL in router.fr._refreshed and time.monotonic() < until:
        threading.Event().wait(0.01)
    assert router.FLEET_URL not in router.fr._refreshed
    assert router.fr._cache[router.FLEET_URL][1] == {"hosts": {}}


def test_cancelling_a_first_request_leaves_its_sibling_waiting(router, broker):
    async def serve():
        async with router.app.router.lifespan_context(router.app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=router.app),
                                         base_url="http://loopback") as client:
                assert await asyncio.to_thread(broker.started.wait, 3)
                assert router.FLEET_URL in router.fr._refreshed
                first = asyncio.create_task(client.get("/v1/models"))
                second = asyncio.create_task(client.get("/v1/models"))
                try:
                    assert (await client.get("/health")).status_code == 503
                    first.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await first
                    assert not second.done()
                finally:
                    broker.release.set()
                assert (await second).json() == {"object": "list", "data": []}
    asyncio.run(serve())
    assert broker.calls == 1


def test_concurrent_first_requests_share_one_discovery(router, broker):
    with TestClient(router.app) as client, ThreadPoolExecutor(max_workers=4) as pool:
        assert broker.started.wait(3)
        pending = [pool.submit(client.get, "/v1/models") for _ in range(4)]
        try:
            # A liveness read must run while the discovery is still blocked.
            assert client.get("/health").status_code == 503
            assert not any(f.done() for f in pending)
        finally:
            broker.release.set()
        assert [f.result(timeout=4).status_code for f in pending] == [200] * 4
    assert broker.calls == 1


def test_broker_error_with_hosts_is_not_a_view_and_late_success_recovers(router, broker, monkeypatch):
    monkeypatch.setenv("HARMONY_ROUTER_VIEW_TIMEOUT_S", "0.5")
    broker.code = 503
    broker.release.set()
    router.VIEW_REFRESH_S = 0.08
    with TestClient(router.app) as client:
        assert broker.started.wait(3)
        assert client.get("/v1/models").status_code == 503
        assert client.get("/health").status_code == 503
        before = time.monotonic()
        for _ in range(3):
            assert client.get("/v1/models").status_code == 503
        assert time.monotonic() - before < 1
        broker.code = 200
        until = time.monotonic() + 3
        while time.monotonic() < until and client.get("/health").status_code != 200:
            threading.Event().wait(0.02)
        assert client.get("/v1/models").status_code == 200


def test_first_chat_routed_once_to_the_actual_worker(router, broker):
    broker.view["hosts"]["local"] = {"nodes": [{
        "peer": router.FLEET_URL + "/livestack", "state": "fresh", "ready": True,
        "kinds": ["llm"], "detail": "resident",
        "units": [{"kind": "unit", "resident": True, "attributes": {"class": "llm"}}],
    }]}
    payload = {"model": "require:class=llm", "messages": [{"role": "user", "content": "x"}]}
    with TestClient(router.app) as client, ThreadPoolExecutor(max_workers=1) as pool:
        assert broker.started.wait(3)
        future = pool.submit(client.post, "/v1/chat/completions", json=payload)
        try:
            assert client.get("/health").status_code == 503
            assert not broker.sent
        finally:
            broker.release.set()
        response = future.result(timeout=4)
        assert response.status_code == 200
        assert response.json()["choices"][0]["message"]["content"] == "ok"
    assert broker.sent == [payload["model"]]
    assert broker.calls == 1


def test_preexisting_view_skips_the_wait_and_stale_view_is_unavailable(router, broker, monkeypatch):
    cache = {router.FLEET_URL: (time.time(), {"hosts": {}})}
    monkeypatch.setattr(router.fr, "_cache", cache)
    with TestClient(router.app) as client, ThreadPoolExecutor(max_workers=1) as pool:
        assert broker.started.wait(3)
        try:
            assert client.get("/health").status_code == 200
            assert pool.submit(client.get, "/v1/models").result(timeout=2).status_code == 200
            cache[router.FLEET_URL] = (time.time() - router.fr.STALE_MAX_S - 1, {"hosts": {}})
            assert client.get("/health").status_code == 503
            assert client.get("/v1/models").status_code == 503
        finally:
            broker.release.set()
    assert broker.calls == 1


def test_refresh_off_does_not_fetch_on_liveness(router, broker):
    router.VIEW_REFRESH_S = 0
    with TestClient(router.app) as client:
        assert client.get("/health").status_code == 200
        assert broker.calls == 0
