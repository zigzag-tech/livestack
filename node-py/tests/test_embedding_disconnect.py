"""Closed sockets through the gateway, embedding process node and real hostd.

A cancelled client task alone cannot show that a queued admission disappeared.
"""
import json
import socket
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi import FastAPI, Request, Response

from livestack_node.process_node import ProcessNode, create_app
from test_exclusive_caller_gone import _admit, _until, serve  # noqa: F401
from test_exclusive_http import _Peer, _broker, _exclusive_body
from test_yakgrid_llm_caller_placement import _facade
from test_yakgrid_llm_fleet_embed import _fleet, srv  # noqa: F401
from test_yakgrid_router import router  # noqa: F401


def _send(address):
    data = json.dumps({"model": "require:class=embed", "input": ["target"]}).encode()
    conn = socket.create_connection(address, timeout=5)
    conn.sendall(b"POST /v1/embeddings HTTP/1.1\r\nHost: test\r\nContent-Type: application/json\r\n"
                 + f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode() + data)
    return conn


def _gateway(srv, monkeypatch, target):
    monkeypatch.setattr(srv, "_EMBED_VIEW", srv._EmbedView())
    monkeypatch.setattr(srv, "_fetch_fleets", lambda *_: [_fleet(target[1])])
    events = []
    original = srv._note_demand

    def record(ctx, outcome, status, *args):
        events.append((outcome, status))
        return original(ctx, outcome, status, *args)

    monkeypatch.setattr(srv, "_note_demand", record)
    return events


@pytest.mark.parametrize("via_gateway", ["process", "facade", "router"])
def test_a_departed_embedding_caller_leaves_the_broker_queue(
        via_gateway, srv, router, serve, tmp_path, monkeypatch):
    peer = _Peer("http://alpha", "alpha", resident=False)
    broker = _broker([peer], time.monotonic)
    port = serve(broker)
    lease = _admit(port, _exclusive_body("reserved"))
    assert lease["granted"]
    calls, demands = [], []
    worker = FastAPI()
    payload = b'{"data":[{"index":0,"embedding":[0.1]}]}'

    @worker.post("/v1/embeddings")
    async def embed(request: Request):
        calls.append((await request.json(), len(node.holds), any(t.done() for t in node.holds.values())))
        return Response(content=payload, media_type="application/json")

    with _facade(worker) as address:
        node = ProcessNode(dict(host_id="node_d", node_id="h:1", kind="embed", device_id="gpu0",
                                port=0, worker_port=address[1], argv=["false"], env={},
                                default_unit="alpha", admit_wait_s=8, grant_retry_s=0,
                                broker_url=f"http://127.0.0.1:{port}",
                                units=[{"kind": "alpha", "footprint": {"vram_bytes": 4000}}],
                                footprints_file=str(tmp_path / "fp.jsonl")))
        # The worker is an already running loopback listener in this process.
        monkeypatch.setattr(node, "_alive", lambda: True)
        node.resident = {"alpha"}
        monkeypatch.setattr(node.demand, "record", lambda **d: demands.append(d["outcome"]))
        with _facade(create_app(node)) as process:
            if via_gateway == "router":
                # The Hub uses this standalone requester. It has a separate
                # upstream client, fleet view and demand record from the facade.
                monkeypatch.setattr(router, "_view", lambda: _fleet(process[1]))
                monkeypatch.setattr(router, "seed_embed_nodes", lambda: [])
                events = []
                monkeypatch.setattr(router.ROUTES, "record", lambda **d:
                                    events.append((d["outcome"], d["http_status"])))
                app = router.app
            else:
                events = _gateway(srv, monkeypatch, process)
                app = srv.app
            with _facade(app) as gateway:
                try:
                    with _send(process if via_gateway == "process" else gateway):
                        assert _until(lambda: len(broker._admission_waiters) == 1)
                    assert _until(lambda: not broker._admission_waiters, timeout=3)
                    assert _until(lambda: demands == ["gave_up"])
                    assert not calls and not node.holds and not node.asks
                    if via_gateway != "process":
                        assert _until(lambda: events == [("abandoned", 499)])
                    # A live caller joins while the same card is still held.
                    with ThreadPoolExecutor(1) as pool:
                        live = pool.submit(httpx.post, f"http://127.0.0.1:{gateway[1]}/v1/embeddings",
                                           json={"model": "require:class=embed", "input": ["live"]},
                                           timeout=8)
                        assert _until(lambda: len(broker._admission_waiters) == 1)
                        assert broker.exclusive_release(lease.pop("lease_id"))
                        response = live.result(timeout=9)
                    assert (response.status_code, response.content) == (200, payload)
                    assert calls == [({"model": "google/embeddinggemma-2", "input": ["live"]}, 1, False)]
                    assert _until(lambda: demands == ["gave_up", "served"])
                    assert not node.holds and not node.asks
                finally:
                    if "lease_id" in lease:
                        broker.exclusive_release(lease["lease_id"])


@pytest.mark.parametrize("partial", [False, True], ids=["inference", "response"])
def test_departure_during_worker_inference_is_not_served(monkeypatch, partial):
    import asyncio
    from threading import Event
    from test_process_node_request_wait import node as make_node

    entered, disconnected = Event(), Event()
    worker = FastAPI()

    @worker.post("/v1/embeddings")
    async def embed(request: Request):
        await request.body()
        if partial:
            from fastapi.responses import StreamingResponse

            async def stream():
                try:
                    yield b"prefix"
                    entered.set()
                    await asyncio.sleep(6)
                    yield b"last"
                finally:
                    disconnected.set()
            return StreamingResponse(stream())
        entered.set()
        deadline = time.monotonic() + 5
        while not await request.is_disconnected():
            assert time.monotonic() < deadline
            await asyncio.sleep(0.02)
        disconnected.set()
        return Response(status_code=499)

    async def grant(unit):
        return {"granted": True, "device_id": "h/gpu0"}

    node = make_node()
    node.resident = {"flux"}
    monkeypatch.setattr(node, "_alive", lambda: True)
    monkeypatch.setattr(node, "admit", grant)
    decisions = []
    monkeypatch.setattr(node.demand, "record", lambda **d: decisions.append(d["outcome"]))
    served = node.last_served
    with _facade(worker) as target:
        node.worker_url = f"http://127.0.0.1:{target[1]}"
        with _facade(create_app(node)) as address:
            with _send(address) as downstream:
                assert entered.wait(3)
                if partial:
                    data = b""
                    while b"prefix" not in data:
                        part = downstream.recv(2048)
                        assert part and len(data) < 8192
                        data += part
                assert node.active == 1
            assert disconnected.wait(3)
            assert _until(lambda: not node.holds)
            assert not node.asks and decisions == ["gave_up"]
            assert node.last_served == served


def test_embedding_departure_cuts_busy_redispatch(srv, monkeypatch):
    from threading import Event
    received, reply = Event(), Event()
    calls = []
    worker = FastAPI()
    monkeypatch.setenv("YAKGRID_EMBED_BUSY_WAIT_S", "1")

    @worker.post("/v1/embeddings")
    def embed():
        calls.append(True)
        received.set()
        assert reply.wait(5)
        return Response(status_code=503, media_type="application/json",
                        content=b'{"error":{"type":"busy"}}')

    with _facade(worker) as target:
        events = _gateway(srv, monkeypatch, target)
        with _facade(srv.app) as gateway:
            try:
                with _send(gateway):
                    assert received.wait(4)
            finally:
                reply.set()
            assert _until(lambda: bool(events) or len(calls) > 1, timeout=3)
            assert calls == [True]
            assert events == [("abandoned", 499)]


@pytest.mark.parametrize("cancel", [False, True])
def test_a_grant_racing_a_departure_only_releases_its_own_hold(monkeypatch, cancel):
    # With independent sockets the OS decides the race. Make the departure
    # observable on the exact receive check after the grant, before dispatch.
    import asyncio
    from fastapi import HTTPException
    from test_process_node_request_wait import node as make_node

    async def race():
        node = make_node()
        monkeypatch.setattr(node, "_alive", lambda: True)
        node.resident = {"flux"}
        served = node.last_served
        decisions = []
        monkeypatch.setattr(node.demand, "record", lambda **d: decisions.append(d["outcome"]))

        async def grant(unit):
            return {"granted": True, "device_id": "h/gpu0"}

        monkeypatch.setattr(node, "admit", grant)
        other = node.attach()
        assert other is not None
        parent = asyncio.current_task()

        class Connection:
            async def is_disconnected(self):
                if not node.asks:
                    return False
                assert len(node.asks) == 1
                assert node.holds[next(iter(node.asks))] is parent
                if cancel:
                    raise asyncio.CancelledError
                return True

        try:
            with pytest.raises(asyncio.CancelledError if cancel else HTTPException) as exc:
                await node.begin_embedding(Connection(), "flux")
            if not cancel:
                assert exc.value.status_code == 499
            assert list(node.holds) == [other]
            assert not node.asks and decisions == ["gave_up"]
            assert node.last_served == served
        finally:
            node.finish(other, used=False)
            await node.http.aclose()

    asyncio.run(race())
