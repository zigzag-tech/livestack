"""Keep the facade, hostd and both HTTP connections real. A canceled asyncio
future alone can look correct in a queue test while hostd still sees a caller.
"""
import asyncio
import contextlib
import json
import socket
import threading
import time

import pytest
import uvicorn

from livestack_node import announce
from test_exclusive_caller_gone import _admit, _until, serve  # noqa: F401
from test_exclusive_http import _Peer, _broker, _exclusive_body
from test_harmony_llm_loop_blocking import srv  # noqa: F401


@contextlib.contextmanager
def _facade(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            assert _until(lambda: server.started)
            yield sock.getsockname()
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


def _caller(address, path, wait=12):
    data = json.dumps({"model": "llm_title", "max_tokens": 12,
                       "messages": [{"role": "user", "content": "check"}],
                       "harmony_max_wait_s": wait}).encode()
    conn = socket.create_connection(address, timeout=5)
    conn.sendall(f"POST /v1/{path} HTTP/1.1\r\nHost: test\r\nContent-Type: application/json\r\n"
                 f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode() + data)
    return conn


@pytest.fixture
def cold(srv, monkeypatch, serve):
    peer = _Peer("http://llm-title", "llm_title", resident=False)
    broker = _broker([peer], time.monotonic)
    port = serve(broker)
    holder = _admit(port, {**_exclusive_body("holder"), "kind": "llm_title"})
    assert holder["granted"] is True
    monkeypatch.setattr(announce, "broker_urls", lambda: [f"http://127.0.0.1:{port}"])
    monkeypatch.setattr(srv, "_held_on_host", lambda name: None)
    monkeypatch.setattr(srv, "_foreign_listener", lambda name: False)
    monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: set()))
    records = []
    monkeypatch.setattr(srv.DEMAND, "record", lambda **d:
                        records.append((d["http_status"], d["outcome"], d["queue_ms"])))
    try:
        yield broker, port, records, peer, holder
    finally:
        if holder:
            assert broker.exclusive_release(holder["lease_id"])


def test_abandoned_cold_chat_releases_hostd_fifo(srv, cold):
    broker, _, records, peer, _ = cold
    with _facade(srv.app) as address:
        with _caller(address, "chat/completions"):
            assert _until(lambda: len(broker._admission_waiters) == 1)
        # The active device holder stays put. The request behind it must
        # disappear before the 12 s queue allowance, with no load.
        assert _until(lambda: not broker._admission_waiters, timeout=2)
        assert _until(lambda: len(records) == 1)
        assert records[0][:2] == (499, "abandoned")
        assert 0 < records[0][2] < 3000
        assert ("warm", "llm_title") not in peer.calls
        # Same held device, connected caller. Its refusal must be delivered.
        with _caller(address, "chat/completions", 0) as conn:
            assert conn.recv(256).startswith(b"HTTP/1.1 503")
        assert records[1][:2] == (503, "refused")


def test_live_waiter_becomes_head_before_device_release(srv, cold):
    from concurrent.futures import ThreadPoolExecutor
    broker, port, records, _, holder = cold
    with _facade(srv.app) as address, ThreadPoolExecutor(max_workers=1) as pool:
        with _caller(address, "completions"):
            assert _until(lambda: len(broker._admission_waiters) == 1)
            live = pool.submit(_admit, port, {"id": "still-here", "kind": "llm_title",
                                               "owner": "test", "wait_s": 5})
            assert _until(lambda: len(broker._admission_waiters) == 2)
        assert _until(lambda: set(broker._admission_waiters) == {"still-here"}, timeout=2)
        assert broker.exclusive_release(holder["lease_id"])
        holder.clear()
        assert live.result(timeout=3)["granted"] is True
        assert not broker._admission_waiters
        assert records[0][:2] == (499, "abandoned")


def test_cancellation_of_the_serving_task_closes_the_broker_connection(srv, cold):
    broker = cold[0]

    class Connected:
        async def is_disconnected(self):
            return False

    async def run():
        task = asyncio.create_task(srv._admit_while_connected(
            Connected(), "llm_title", queue_wait_s=10))
        assert await asyncio.to_thread(_until, lambda: bool(broker._admission_waiters))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(_until, lambda: not broker._admission_waiters, 2)

    asyncio.run(run())


def test_disconnect_during_retry_delay_stops_it(srv, cold, monkeypatch):
    records = cold[2]
    attempts = []

    def draining(*args, **kwargs):
        attempts.append(kwargs["queue_wait_s"])
        return {"granted": False, "retry_after_s": 8, "reason": "draining"}

    monkeypatch.setattr(srv, "admit", draining)
    with _facade(srv.app) as address:
        with _caller(address, "chat/completions"):
            assert _until(lambda: bool(attempts))
        assert _until(lambda: len(records) == 1, timeout=2)
        assert records[0][:2] == (499, "abandoned")
        assert 0 < records[0][2] < 3000
        assert attempts == [12]


def test_disconnect_during_readmission_gives_back_the_engine_slot(srv, cold, monkeypatch):
    broker, _, records, _, _ = cold
    ask = srv.admit
    attempts = []
    loads = []

    def one_grant(*args, **kwargs):
        attempts.append(kwargs["queue_wait_s"])
        if len(attempts) == 1:
            return {"granted": True, "kind": "llm_title"}
        return ask(*args, **kwargs)

    def lost(unit, evictions_seen=None):
        loads.append(unit)
        raise srv._NoRoom("an eviction won")

    def slots():
        return srv._QUEUES.status("llm_title", srv._max_concurrent("llm_title"))["in_flight"]

    monkeypatch.setattr(srv, "admit", one_grant)
    monkeypatch.setattr(srv, "_ensure_on_gpu", lost)
    with _facade(srv.app) as address:
        with _caller(address, "chat/completions"):
            assert _until(lambda: len(broker._admission_waiters) == 1)
            assert slots() == 1
        assert _until(lambda: not broker._admission_waiters and slots() == 0, timeout=2)
        assert _until(lambda: len(records) == 1)
        assert records[0][:2] == (499, "abandoned")
        assert 0 < records[0][2] < 3000
        assert len(attempts) == 2 and 0 < attempts[1] < attempts[0] == 12
        assert loads == ["llm_title"]


def test_a_grant_crossing_a_disconnect_never_starts_a_load(srv, monkeypatch):
    # A socket test cannot schedule a disconnect exactly inside a fast grant.
    class Race:
        gone = False

        async def is_disconnected(self):
            return self.gone

    caller = Race()
    asks = []

    def grant(*args, **kwargs):
        asks.append(1)
        caller.gone = True
        return {"granted": True, "kind": "llm_title"}

    monkeypatch.setattr(srv, "admit", grant)
    with pytest.raises(srv._CallerGone):
        asyncio.run(srv._admit_while_connected(caller, "llm_title"))
    with pytest.raises(srv._CallerGone):
        asyncio.run(srv._admit_while_connected(caller, "llm_title"))
    assert len(asks) == 1
