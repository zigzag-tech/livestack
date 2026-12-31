"""Private seed embed peers (`YAKGRID_EMBED_SEED_PEERS`) and `scope` grants on /v1/embeddings.

A loopback embed node with LIVESTACK_REGISTER=0 never joins a shared broker's
/fleet, so no other machine's router can route to it. A router naming it in
YAKGRID_EMBED_SEED_PEERS discovers its declared unit attributes from the node
itself, prefers it locally, and falls back to fleet nodes when it cannot serve.
Separately, a node row carrying a `scope` owner grant is only offered to callers
whose credential resolves to an owner that scope admits.
"""
import asyncio
import importlib.util
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

HERE = Path(__file__).resolve().parents[1] / "examples" / "yakgrid-llm"
sys.path.insert(0, str(HERE))
import fleet_embed as fe  # noqa: E402
import fleet_route  # noqa: E402
from livestack_node.fleet_auth import Principal  # noqa: E402


@pytest.fixture(scope="module")
def router():
    spec = importlib.util.spec_from_file_location("yakgrid_router_seeds_scope", HERE / "router.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["yakgrid_router_seeds_scope"] = module
    spec.loader.exec_module(module)
    return module


class _EmbedStub:
    def __init__(self, model="google/embeddinggemma-2", host_id="stub-host"):
        self.model = model
        self.host_id = host_id
        self.ready = True
        self.resident = True
        self.post_status = 200
        self.attrs = {"class": "embed", "model": model, "dim": 512, "modality": "text+image"}
        self.got = []
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _json(self, status, obj):
                raw = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/livestack/capability":
                    return self._json(200, {"kind": "embed", "host_id": outer.host_id, "ready": outer.ready})
                if self.path == "/livestack/residence":
                    return self._json(200, {"units": [
                        {"kind": "embed_x", "resident": outer.resident, "attributes": outer.attrs}]})
                if self.path == "/livestack/health":
                    return self._json(200, {"status": "ok"})
                return self._json(404, {"detail": "not mounted at root"})

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("content-length") or 0))
                body = json.loads(raw or b"{}")
                outer.got.append(body)
                if outer.post_status != 200:
                    return self._json(outer.post_status, {"error": {"message": "busy"}})
                out = {"object": "list", "model": body["model"],
                       "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}]}
                raw = json.dumps(out).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("x-compute-ms", "1.0")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def _fleet_view(*rows):
    return {"generated_at": time.time(), "hosts": {"h": {"nodes": list(rows)}}}


def _fleet_row(base, model="google/embeddinggemma-2", scope=None):
    row = {"peer": f"{base}/livestack", "state": "fresh", "ready": True, "kinds": ["embed"],
           "probe_ms": 50.0, "units": [{"kind": "embed", "resident": True,
                                        "attributes": {"class": "embed", "model": model, "dim": 512}}]}
    if scope is not None:
        row["scope"] = scope
    return row


class _Rows:
    def record(self, **kw):
        pass


@pytest.fixture(autouse=True)
def _clean_router_state(router, monkeypatch):
    monkeypatch.setenv("YAKGRID_EMBED_SEED_TTL_S", "0")
    monkeypatch.delenv("YAKGRID_EMBED_SEED_PEERS", raising=False)
    fe._SEED_CACHE.clear()
    monkeypatch.setattr(router, "EMBED_DISTANCE", fe.NetDistance())
    router._EMBED_PINGS.clear()
    monkeypatch.setattr(router, "_PRINCIPALS", {})
    monkeypatch.setattr(router, "ROUTES", _Rows())
    monkeypatch.setattr(router, "FLEET_URL", "http://fleet.invalid:8801")
    monkeypatch.setattr(fleet_route, "fleet_view", lambda *a, **k: _fleet_view())


# --- scope grants in fleet_embed ----------------------------------------------

def test_scope_grant_admits_only_its_owner_namespace():
    unscoped = {"base": "u", "model": "m", "attrs": {"class": "embed", "model": "m"}, "scope": None}
    scoped = {"base": "s", "model": "m", "attrs": {"class": "embed", "model": "m"},
              "scope": {"kind": "owner", "id": "alice"}}
    nodes = [scoped, unscoped]
    assert fe.pick({"class": "embed"}, nodes, owner=None)["base"] == "u"
    assert fe.pick({"class": "embed"}, nodes, owner="bob")["base"] == "u"
    assert fe.pick({"class": "embed"}, [scoped], owner=None) is None
    assert fe.pick({"class": "embed"}, [scoped], owner="bob") is None
    assert fe.pick({"class": "embed"}, [scoped], owner="alice")["base"] == "s"
    assert fe.pick({"class": "embed"}, [scoped], owner="alice:sub")["base"] == "s"


def test_ambiguity_is_checked_only_among_nodes_the_owner_may_use():
    # A model only reachable on someone else's private node cannot make an
    # otherwise unambiguous need fail with AmbiguousEmbedder.
    private_other = {"base": "p", "model": "other-model", "attrs": {"class": "embed", "model": "other-model"},
                     "scope": {"kind": "owner", "id": "alice"}}
    mine = {"base": "m", "model": "gemma", "attrs": {"class": "embed", "model": "gemma"}}
    assert fe.pick({"class": "embed"}, [private_other, mine], owner="bob")["base"] == "m"
    with pytest.raises(fe.AmbiguousEmbedder):
        fe.pick({"class": "embed"}, [private_other, mine], owner="alice")


def test_embed_nodes_preserves_scope():
    nodes = fe.embed_nodes([_fleet_view(_fleet_row("http://127.0.0.1:9", scope={"kind": "owner", "id": "alice"}))])
    assert nodes[0]["scope"] == {"kind": "owner", "id": "alice"}


# --- fetch_seed_nodes ---------------------------------------------------------

def test_fetch_seed_nodes_reads_real_attributes_and_skips_unready_or_dead():
    good = _EmbedStub(model="m-seed", host_id="loopback-host")
    cold = _EmbedStub(model="m-cold", host_id="cold-host")
    cold.ready = False
    try:
        fake_map = {good.base: good, cold.base: cold}

        class _Resp:
            def __init__(self, status, obj):
                self.status_code = status
                self._obj = obj
            def json(self):
                return self._obj

        import httpx
        def fake_get(url, timeout=None):
            for base, stub in fake_map.items():
                if url.startswith(base):
                    r = httpx.get(url, timeout=timeout)
                    return _Resp(r.status_code, r.json())
            raise AssertionError(url)

        got = fe.fetch_seed_nodes([good.base, cold.base, "http://127.0.0.1:1"], get=fake_get)
        assert len(got) == 1
        n = got[0]
        assert n["base"] == good.base and n["host"] == "loopback-host"
        assert n["model"] == "m-seed" and n["attrs"]["dim"] == 512 and n["seed"] is True
    finally:
        good.close()
        cold.close()


# --- router behaviour ---------------------------------------------------------

def test_unregistered_loopback_seed_serves_when_broker_view_is_unavailable(router, monkeypatch):
    seed = _EmbedStub(model="google/embeddinggemma-2")
    monkeypatch.setenv("YAKGRID_EMBED_SEED_PEERS", seed.base)
    try:
        def down(*a, **k):
            raise HTTPException(status_code=503, detail="no fleet view")
        monkeypatch.setattr(router, "_view", down)
        r = TestClient(router.app).post("/v1/embeddings", json={
            "model": "require:class=embed,dim=512", "input": ["雪山湖泊"], "yakgrid_requires": {"class": "embed"}})
        assert r.status_code == 200, r.text
        assert len(seed.got) == 1
        assert seed.got[0]["model"] == "google/embeddinggemma-2"
        assert "yakgrid_requires" not in seed.got[0]
    finally:
        seed.close()


def test_bulk_embedding_prefers_warm_accelerator_and_keeps_cpu_fallback(router, monkeypatch):
    cpu, gpu = _EmbedStub(), _EmbedStub()
    try:
        rows = [_fleet_row(cpu.base), _fleet_row(gpu.base)]
        for row, backend in zip(rows, ("cpu", "vulkan")):
            row["units"][0]["attributes"]["backend"] = backend
        monkeypatch.setattr(fleet_route, "fleet_view", lambda *a, **k: _fleet_view(*rows))
        router.EMBED_DISTANCE.record(cpu.base, 30.0, 0)
        router.EMBED_DISTANCE.record(gpu.base, 180.0, 0)
        client = TestClient(router.app)

        def run(count, **options):
            body = {"model": "require:class=embed", "input": ["passage"] * count, **options}
            assert client.post("/v1/embeddings", json=body).status_code == 200

        run(8)
        assert len(cpu.got) == 1 and not gpu.got
        run(16)
        assert len(cpu.got) == 1 and len(gpu.got) == 1
        run(16, workload="query")
        run(1, workload="bulk")
        run(16, model="require:class=embed,backend=cpu")
        assert len(cpu.got) == 3 and len(gpu.got) == 2
        gpu.post_status = 503
        run(16)
        assert len(gpu.got) == 3 and len(cpu.got) == 4
        assert gpu.got[-1] == cpu.got[-1]
    finally:
        cpu.close()
        gpu.close()


def test_router_prefers_local_seed_then_falls_back_to_fleet_when_it_cannot_serve(router, monkeypatch):
    seed = _EmbedStub(model="m1")
    fleet_node = _EmbedStub(model="m1")
    try:
        monkeypatch.setenv("YAKGRID_EMBED_SEED_PEERS", seed.base)
        monkeypatch.setattr(fleet_route, "fleet_view", lambda *a, **k: _fleet_view(_fleet_row(fleet_node.base, "m1")))
        # Measured loopback seed distance vs a farther fleet node (both are loopback stubs here).
        router.EMBED_DISTANCE.record(seed.base, 5.0, 0)
        router.EMBED_DISTANCE.record(fleet_node.base, 200.0, 0)
        client = TestClient(router.app)
        r = client.post("/v1/embeddings", json={"model": "require:class=embed", "input": "hi"})
        assert r.status_code == 200 and len(seed.got) == 1 and len(fleet_node.got) == 0
        # Seed still healthy on GET /capability, but its engine fails this POST:
        # candidate loop must move on to the fleet node of the same model.
        seed.post_status = 503
        r = client.post("/v1/embeddings", json={"model": "require:class=embed", "input": "hi"})
        assert r.status_code == 200 and len(seed.got) == 2 and len(fleet_node.got) == 1
    finally:
        seed.close()
        fleet_node.close()


def test_router_enforces_scope_grant_for_anonymous_and_token_owners(router, monkeypatch):
    alice_node = _EmbedStub(model="m1")
    pooled_node = _EmbedStub(model="m1")
    try:
        monkeypatch.setattr(fleet_route, "fleet_view", lambda *a, **k: _fleet_view(
            _fleet_row(alice_node.base, "m1", scope={"kind": "owner", "id": "alice"})))
        client = TestClient(router.app)
        # Only a private scoped node is visible to an anonymous caller -> no match.
        r = client.post("/v1/embeddings", json={"model": "require:class=embed", "input": "hi"})
        assert r.status_code == 503 and alice_node.got == []

        # With a shared pooled node also present, anonymous and other owners use only the pooled one.
        monkeypatch.setattr(fleet_route, "fleet_view", lambda *a, **k: _fleet_view(
            _fleet_row(pooled_node.base, "m1"),
            _fleet_row(alice_node.base, "m1", scope={"kind": "owner", "id": "alice"})))
        r = client.post("/v1/embeddings", json={"model": "require:class=embed", "input": "hi"})
        assert r.status_code == 200 and len(pooled_node.got) == 1 and alice_node.got == []

        monkeypatch.setattr(router, "_PRINCIPALS", {
            "tok-a": Principal(name="svc-a", owner="alice"),
            "tok-b": Principal(name="svc-b", owner="bob"),
        })
        r = client.post("/v1/embeddings", json={"model": "require:class=embed", "input": "hi"},
                        headers={"authorization": "Bearer tok-b"})
        assert r.status_code == 200 and len(pooled_node.got) == 2 and alice_node.got == []
        # On Alice's private node alone, her token admits her while Bob's still gets 503.
        monkeypatch.setattr(fleet_route, "fleet_view", lambda *a, **k: _fleet_view(
            _fleet_row(alice_node.base, "m1", scope={"kind": "owner", "id": "alice"})))
        r = client.post("/v1/embeddings", json={"model": "require:class=embed", "input": "hi"},
                        headers={"authorization": "Bearer tok-a"})
        assert r.status_code == 200 and len(alice_node.got) == 1
        r = client.post("/v1/embeddings", json={"model": "require:class=embed", "input": "hi"},
                        headers={"authorization": "Bearer tok-b"})
        assert r.status_code == 503 and len(alice_node.got) == 1
        # A fixed-owner token cannot assert someone else's owner header to reach their node.
        r = client.post("/v1/embeddings", json={"model": "require:class=embed", "input": "hi"},
                        headers={"authorization": "Bearer tok-b", "x-yakgrid-owner": "alice"})
        assert r.status_code == 403 and len(alice_node.got) == 1
    finally:
        alice_node.close()
        pooled_node.close()


def test_ping_embed_node_measures_facade_prefixed_health(router):
    stub = _EmbedStub()
    try:
        asyncio.run(router._ping_embed_node(stub.base))
        assert stub.base in router.EMBED_DISTANCE.samples
    finally:
        stub.close()
