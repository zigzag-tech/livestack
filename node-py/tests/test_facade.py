"""REST facade over attach()+polycore. Driven via httpx ASGITransport (starlette's
TestClient is incompatible with some httpx versions). Skipped without deps."""

import asyncio

import pytest

pytest.importorskip("livestack_node")
pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from fastapi import FastAPI  # noqa: E402
from livestack_node import ManagedUnit, ResidencyPolicy, noop_free  # noqa: E402

from livestack_node import attach  # noqa: E402


def make_app():
    units = {
        n: ManagedUnit(n, loader=(lambda n=n: f"m:{n}"), freer=noop_free,
                       residency_policy=(ResidencyPolicy.HARD_PIN if n == "asr"
                                         else ResidencyPolicy.UNPINNED))
        for n in ("asr", "diarize")
    }
    app = FastAPI()
    manager, coord = attach(app, host_id="h", kind="polyasr", units=units,
                            idle_seconds=120, coload=True, gpu_call=lambda fn: fn())
    return app, manager


def run(coro):
    return asyncio.run(coro)


def client_for(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def test_lease_warms_and_releases():
    app, manager = make_app()

    async def scenario():
        async with client_for(app) as c:
            r = await c.post("/livestack/lease", json={"kind": "diarize", "owner_id": "o"})
            assert r.status_code == 200
            lease_id = r.json()["lease_id"]
            assert "diarize" in manager.resident          # warmed on acquire
            assert (await c.post(f"/livestack/lease/{lease_id}/heartbeat")).status_code == 200
            assert (await c.post(f"/livestack/lease/{lease_id}/release")).json()["released"] is True

    run(scenario())


def test_evict_pinned_409():
    app, manager = make_app()

    async def scenario():
        async with client_for(app) as c:
            await c.post("/livestack/model/warm", json={"unit": "asr"})
            r = await c.post("/livestack/model/evict", json={"unit": "asr"})
            assert r.status_code == 409

    run(scenario())


def test_health_and_capability():
    app, _ = make_app()

    async def scenario():
        async with client_for(app) as c:
            assert (await c.get("/livestack/health")).json()["status"] == "ok"
            cap = (await c.get("/livestack/capability")).json()
            assert cap["kind"] == "polyasr"
            assert set(cap["units"]) == {"asr", "diarize"}

    run(scenario())


# -- readiness descriptor -----------------------------------------------------
#
# /capability is what a consumer reads INSTEAD of scraping /health, whose shape
# is each server's own business. `ready` must mean "fit to serve", never "a port
# answered" — that distinction is the whole reason the descriptor exists.

def make_ready_app(readiness):
    units = {"asr": ManagedUnit("asr", loader=lambda: "m", freer=noop_free,
                                residency_policy=ResidencyPolicy.HARD_PIN)}
    app = FastAPI()
    attach(app, host_id="h", kind="polyasr", units=units, idle_seconds=120,
           coload=True, gpu_call=lambda fn: fn(), readiness=readiness)
    return app


def test_capability_reports_not_ready_before_anything_is_resident():
    app = make_ready_app(None)
    async def go():
        async with client_for(app) as c:
            return (await c.get("/livestack/capability")).json()
    cap = run(go())
    assert cap["ready"] is False
    assert cap["kind"] == "polyasr"
    assert cap["units"] == ["asr"]


def test_the_servers_own_probe_decides_fitness():
    app = make_ready_app(lambda: {"ready": True, "detail": "streaming probe ok",
                                  "model": "Qwen3-ASR-1.7B", "concurrency": 3})
    async def go():
        async with client_for(app) as c:
            return (await c.get("/livestack/capability")).json()
    cap = run(go())
    assert cap["ready"] is True
    assert cap["model"] == "Qwen3-ASR-1.7B"
    assert cap["concurrency"] == 3


def test_a_readiness_probe_that_throws_is_not_ready():
    """Falling back to the generic answer would claim fitness we just failed to
    establish — the direction that sends audio to a broken engine."""
    def boom():
        raise RuntimeError("model handle is gone")
    app = make_ready_app(boom)
    async def go():
        async with client_for(app) as c:
            return (await c.get("/livestack/capability")).json()
    cap = run(go())
    assert cap["ready"] is False
    assert "model handle is gone" in cap["detail"]


# -- device identity ----------------------------------------------------------

def test_an_explicit_device_id_is_reported_on_capability_and_residence():
    """The node knows which card it is on; the broker must be told, not left to
    infer it from a name. Before this, a second polyasr on one host needed a FAKE
    host_id to get its own device id."""
    units = {"asr": ManagedUnit("asr", loader=lambda: "m", freer=noop_free,
                                residency_policy=ResidencyPolicy.UNPINNED)}
    app = FastAPI()
    attach(app, host_id="h", kind="polyasr", units=units, idle_seconds=120,
           coload=True, gpu_call=lambda fn: fn(), device_id="h/3f9a1c22")

    async def go():
        async with client_for(app) as c:
            return ((await c.get("/livestack/capability")).json(),
                    (await c.get("/livestack/residence")).json())
    cap, res = run(go())
    assert cap["device_id"] == "h/3f9a1c22"
    # The two endpoints must never disagree — the broker reads them as one node.
    assert res["device_id"] == cap["device_id"]


def test_the_env_names_the_device_when_the_server_does_not(monkeypatch):
    monkeypatch.setenv("LIVESTACK_DEVICE_ID", "h/from-env")
    units = {"asr": ManagedUnit("asr", loader=lambda: "m", freer=noop_free,
                                residency_policy=ResidencyPolicy.UNPINNED)}
    app = FastAPI()
    attach(app, host_id="h", kind="polyasr", units=units, idle_seconds=120,
           coload=True, gpu_call=lambda fn: fn())

    async def go():
        async with client_for(app) as c:
            return (await c.get("/livestack/capability")).json()
    assert run(go())["device_id"] == "h/from-env"


def test_a_node_with_no_accelerator_is_the_machines_gpu0(monkeypatch):
    """With no CUDA/MLX visible the id is still the MACHINE's (096328b4: a node's chosen
    name is not device identity), here pinned by LIVESTACK_MACHINE_ID."""
    monkeypatch.delenv("LIVESTACK_DEVICE_ID", raising=False)
    monkeypatch.setenv("LIVESTACK_MACHINE_ID", "h")
    from livestack_node.facade import resolve_device_id
    import builtins
    real_import = builtins.__import__

    def no_accelerator(name, *a, **k):
        if name in ("torch", "mlx.core"):
            raise ImportError(name)
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_accelerator)
    assert resolve_device_id("h") == "h/gpu0"


def test_a_node_can_advertise_a_reachable_host_not_just_loopback(monkeypatch):
    """A node announces its own facade URL, and until now that was always
    `127.0.0.1`. Right for the host broker on the same machine; wrong for a
    fleet broker on another, which would register a peer it can never reach —
    and that peer would sit `suspect` forever with a connect error, looking like
    a dead node rather than a misconfigured address.

    The node cannot infer this (it does not reliably know its own mesh address,
    and a POST shows the broker a source address, not a listening port), so it is
    the operator's to state — with a default that keeps single-machine
    deployments working with nothing set."""
    announced = []
    monkeypatch.setattr("livestack_node.announce.start_registrar",
                        lambda url, **kw: announced.append(url))
    monkeypatch.setenv("LIVESTACK_NODE_HOST", "100.64.215.1")
    units = {"asr": ManagedUnit("asr", loader=lambda: "m", freer=noop_free,
                                residency_policy=ResidencyPolicy.UNPINNED)}
    attach(FastAPI(), host_id="h", kind="polyasr", units=units, idle_seconds=120,
           coload=True, gpu_call=lambda fn: fn(), port=8766)
    assert announced == ["http://100.64.215.1:8766/livestack"]

    announced.clear()
    monkeypatch.delenv("LIVESTACK_NODE_HOST")
    attach(FastAPI(), host_id="h", kind="polyasr", units=units, idle_seconds=120,
           coload=True, gpu_call=lambda fn: fn(), port=8766)
    assert announced == ["http://127.0.0.1:8766/livestack"]


def test_device_identity_is_the_card_not_the_node_name():
    """Three processes sharing one GPU must report ONE device id.

    `host_id` is a name a node picks for itself, so putting it in device
    identity made one RTX 3090 announce itself three times —
    node-a/4bac2869, node-a-b/4bac2869 and
    node-a-gpu0/4bac2869. The planner then split one card's free memory
    three ways, and dispatch could not match a grant to a peer: a unit was
    placed on one spelling while the only node serving it answered to another,
    so the grant succeeded and nothing ever loaded.
    """
    from livestack_node.facade import resolve_device_id
    ids = {resolve_device_id(h) for h in
           ("node-a", "node-a-b", "node-a-gpu0")}
    assert len(ids) == 1, f"same machine, same card, different ids: {ids}"


def test_an_explicit_device_id_still_wins():
    """Operator intent is not second-guessed."""
    from livestack_node.facade import resolve_device_id
    assert resolve_device_id("anything", "fixed/id") == "fixed/id"
