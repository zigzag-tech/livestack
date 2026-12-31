"""A cold HTTP call can own a socket with zero engine slots or active named grants."""
import asyncio
import contextlib
import json
from pathlib import Path
import socket
import threading

import httpx
import pytest

from livestack_node import drain_actions, drains
from test_yakgrid_llm_regional_routing import node, srv  # noqa: F401
from test_yakgrid_llm_safe_restart import sr
from test_yakgrid_reader_disconnect import _listener, _until
from unit_queue import Queues


def _chat(client, base, rid):
    return client.post(base + "/v1/chat/completions",
                       headers={"x-request-id": rid, "x-yakgrid-routed": "test;expect=cold;v=1"},
                       json={"model": "require:class=llm,params_b>=20", "max_tokens": 1,
                             "messages": [{"role": "user", "content": "check"}]})


def _local(srv, node, tmp_path, monkeypatch):
    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    monkeypatch.setattr(srv, "_QUEUES", Queues())
    monkeypatch.setattr(srv, "_vllm_up", lambda *a, **kw: False)
    monkeypatch.setattr(srv.DEMAND, "status", lambda: {"enabled": True}, raising=False)
    monkeypatch.setattr(srv, "_fleet_inventory", lambda: {})
    return drains.DrainStore()


def test_admission_before_a_slot_is_visible_to_both_drains(srv, node, tmp_path, monkeypatch):
    _local(srv, node, tmp_path, monkeypatch)
    entered, finish = threading.Event(), threading.Event()
    admit = srv.admit

    # Stall precisely at broker admission. No engine or GPU is involved.
    def waiting(*args, **kwargs):
        entered.set()
        assert finish.wait(15)
        return admit(*args, **kwargs)

    monkeypatch.setattr(srv, "admit", waiting)

    async def exercise():
        async with _listener(srv.app) as base, httpx.AsyncClient(timeout=20) as client:
            pending = asyncio.create_task(_chat(client, base, "cold"))
            try:
                await _until(entered.is_set, "no cold admission")
                cap = (await client.get(base + "/livestack/capability")).json()
                assert cap["load"]["in_flight"] == 0
                assert not any(srv._QUEUES.status(name, 1)["in_flight"] for name in srv.SPECS)
                reasons = await asyncio.to_thread(sr.activity, base)
                broker = await asyncio.to_thread(drain_actions.node_busy, base + "/livestack")
                assert any("open request" in r for r in reasons), reasons
                assert any("open request" in r for r in broker), broker
                assert cap["load"]["requests_open"] == 1
                assert (await client.get(base + "/health")).json()["requests_open"] == 1
            finally:
                finish.set()
                response = await pending
            assert response.status_code == 503
            assert await asyncio.to_thread(sr.activity, base) == []
            assert await asyncio.to_thread(drain_actions.node_busy, base + "/livestack") == []
            assert node["admit"] == 1

    asyncio.run(exercise())


def test_a_node_fence_defers_cold_calls_before_asking_for_a_placement(srv, node, tmp_path, monkeypatch):
    store = _local(srv, node, tmp_path, monkeypatch)

    async def exercise():
        async with _listener(srv.app) as base, httpx.AsyncClient(timeout=10) as client:
            drain = store.start("node", srv.SELF_BASE + "/livestack", [], "upgrade", 60, None)
            r = await _chat(client, base, "cold-new")
            assert r.status_code == 429
            assert r.json()["detail"]["drain_id"] == drain["drain_id"]
            assert node["admit"] == node["ensure"] == 0
            row, = node["demand"]
            assert row["request_id"] == "cold-new" and row["drain_id"] == drain["drain_id"]
            assert row["http_status"] == 429 and row["outcome"] == "refused"
            store.update(drain["drain_id"], state="cancelled")
            assert (await _chat(client, base, "again")).status_code == 503
            assert node["admit"] == 1

    asyncio.run(exercise())


def test_legacy_listener_cannot_be_idle_with_an_accepted_connection():
    if not sr.sys.platform.startswith("linux"):
        pytest.skip("Linux listener handover")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        host, port = listener.getsockname()
        base = f"http://{host}:{port}"
        assert not sr.local_clients(base)
        with socket.create_connection((host, port), timeout=2) as client:
            with contextlib.closing(listener.accept()[0]):
                client.sendall(b"POST /v1/chat/completions HTTP/1.1\r\n")
                assert sr.local_clients(base)
        assert not sr.local_clients(base)


@pytest.mark.parametrize("ending, streaming", [
    ("complete", True), ("complete", False),
    ("disconnect", True), ("disconnect", False), ("truncated", False),
])
def test_open_stream_is_counted_until_the_final_byte_or_reader_disconnect(
        ending, streaming, srv, node, tmp_path, monkeypatch):
    from livestack_node.demand_log import demand_log_from_env

    _local(srv, node, tmp_path, monkeypatch)
    disconnect = ending == "disconnect"
    monkeypatch.setenv("YAKGRID_DEMAND_LOG_DIR", str(tmp_path))
    monkeypatch.setenv("YAKGRID_DEMAND_LOG_AGE_DAYS", "1")
    demand = demand_log_from_env("body-outcome")
    monkeypatch.setattr(srv, "DEMAND", demand)
    monkeypatch.setattr(srv, "SPEED", srv.SpeedStats())
    name = "llm_title"
    history = srv.ServiceHistory()
    monkeypatch.setattr(srv, "_SERVICE_HISTORY", history)
    monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: {name}))
    monkeypatch.setattr(srv, "_vllm_up", lambda *a, **kw: True)
    monkeypatch.setattr(srv, "_max_concurrent", lambda unit: 1)

    async def exercise():
        release = asyncio.Event()
        gone = asyncio.Event()

        async def engine(scope, receive, send):
            assert scope["type"] == "http"
            while (await receive()).get("more_body"):
                pass
            headers = [(b"content-type", b"text/event-stream" if streaming else b"application/json")]
            if ending == "truncated":
                headers.append((b"content-length", b"8192"))
            await send({"type": "http.response.start", "status": 200, "headers": headers})
            # A plausible timing is present even if the rest of the body never arrives.
            chunk = b'data: {"choices":[],"timings":{"predicted_per_second":23.5}}\n\n'
            if not streaming:
                # Valid token counts are present even before a disconnect or short read.
                chunk = (b'{"choices":[{"message":{"content":"ok"}}],"usage":{"completion_tokens":1},'
                         b'"timings":{"predicted_per_second":23.5}}')
            await send({"type": "http.response.body", "body": chunk,
                        "more_body": True})
            if disconnect:
                msg = await asyncio.wait_for(receive(), 5)
                assert msg["type"] == "http.disconnect"
                gone.set()
            else:
                await asyncio.wait_for(release.wait(), 5)
                if ending == "truncated":
                    return  # real server closes with fewer bytes than advertised
                await send({"type": "http.response.body", "body": b"data: [DONE]\n\n" if streaming else b" "})

        async with _listener(engine) as upstream, _listener(srv.app) as base:
            monkeypatch.setattr(srv, "_base_of", lambda unit: upstream)
            async with httpx.AsyncClient(timeout=8) as client:
                async with client.stream("POST", base + "/v1/chat/completions",
                                         headers={"x-yakgrid-routed": "test;expect=warm;v=1"},
                                         json={"model": "require:class=llm", "stream": streaming, "max_tokens": 200,
                                               "messages": [{"role": "user", "content": "check"}]}) as r:
                    assert r.status_code == 200
                    chunks = r.aiter_raw()
                    assert b"choices" in await anext(chunks)
                    assert (await client.get(base + "/health")).json()["requests_open"] == 1
                    assert srv._QUEUES.status(name, 1)["in_flight"] == 1
                    if not disconnect:
                        release.set()
                        if ending == "truncated":
                            with pytest.raises(httpx.RemoteProtocolError):
                                _ = [b async for b in chunks]
                        else:
                            assert b"".join([b async for b in chunks]) == (b"data: [DONE]\n\n" if streaming else b" ")
                if disconnect:
                    await asyncio.wait_for(gone.wait(), 6)
                await _until(lambda: not srv._requests_open(), "open request counter leaked")
                assert srv._busy() == 0
                assert srv._QUEUES.status(name, 1)["in_flight"] == 0
                completed = ending == "complete"
                samples = history.quote(name, {"max_tokens": 200}, 50)["samples"]
                assert samples == int(completed and not streaming)
                assert await asyncio.to_thread(sr.activity, base) == []
                await _until(lambda: demand.written == 1, "missing terminal demand")
                [row] = [json.loads(line) for line in Path(demand.path).read_text().splitlines()]
                expected = {"complete": ("ok", 200), "truncated": ("transport", 502),
                            "disconnect": ("abandoned", 499)}
                assert (row["outcome"], row["http_status"]) == expected[ending]
                assert row["decode_tok_s"] == (23.5 if completed else None)
                assert bool(row.get("bounded_generation_sample")) == (completed and not streaming)
                assert bool(srv.SPEED.summary(name)) == completed
                assert srv.SpeedStats().seed(demand.path) == int(completed)

    asyncio.run(exercise())


def test_early_client_disconnect_while_uploading_returns_to_idle(srv, node, tmp_path, monkeypatch):
    _local(srv, node, tmp_path, monkeypatch)

    async def exercise():
        async with _listener(srv.app) as base:
            _, w = await asyncio.open_connection("127.0.0.1", int(base.rsplit(":", 1)[1]))
            w.write(b"POST /v1/classifier HTTP/1.1\r\nHost: localhost\r\nContent-Length: 50\r\n\r\n{")
            await w.drain()
            try:
                await _until(lambda: srv._requests_open() == 1, "request body still pending")
                assert srv._busy() == 0
            finally:
                w.close()
                await w.wait_closed()
            await _until(lambda: not srv._requests_open(), "upload disconnect leaked work")
            assert not node["admit"]

    asyncio.run(exercise())


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/classifier"])
def test_stalled_upload_cannot_hold_a_drain(path, srv, node, tmp_path, monkeypatch):
    _local(srv, node, tmp_path, monkeypatch)
    monkeypatch.setattr(srv, "_BODY_IDLE_TIMEOUT_S", 0.2)

    async def exercise():
        async with _listener(srv.app) as base:
            r, w = await asyncio.open_connection("127.0.0.1", int(base.rsplit(":", 1)[1]))
            try:
                w.write(f"POST {path} HTTP/1.1\r\nHost: localhost\r\nContent-Length: 50\r\n\r\n{{".encode())
                await w.drain()
                await _until(lambda: srv._requests_open() == 1, "upload never counted")
                headers = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 2)
                assert b" 408 " in headers and b"connection: close" in headers.lower()
                await asyncio.wait_for(r.read(), 2)  # the socket must close too
                await _until(lambda: not srv._requests_open(), "upload timeout held drain")
                assert srv._busy() == 0 and not node["admit"]
            finally:
                w.close()
                await w.wait_closed()

    asyncio.run(exercise())


def test_upload_timeout_resets_with_progress_and_ends_at_last_chunk(srv, monkeypatch):
    monkeypatch.setattr(srv, "_BODY_IDLE_TIMEOUT_S", 0.3)
    events = [{"type": "http.request", "body": b"x", "more_body": i < 3} for i in range(4)]

    async def receive():
        if events:
            await asyncio.sleep(0.1)
            return events.pop(0)
        await asyncio.sleep(0.4)  # a stream can wait for disconnect indefinitely
        return {"type": "http.disconnect"}

    async def app(scope, receive, send):
        while (await receive()).get("more_body"):
            pass
        assert (await receive())["type"] == "http.disconnect"

    asyncio.run(srv._CountRequests(app)({"type": "http", "path": "/v1/chat/completions"}, receive, None))
    assert not srv._requests_open()


def test_transport_check_refuses_unknown_listener():
    with pytest.raises(RuntimeError, match="loopback"):
        sr.local_clients("http://example.invalid:8188")
    if not sr.sys.platform.startswith("linux"):
        pytest.skip("Linux listener handover")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        with pytest.raises(RuntimeError, match="not observed"):
            sr.local_clients(f"http://127.0.0.1:{sock.getsockname()[1]}")
