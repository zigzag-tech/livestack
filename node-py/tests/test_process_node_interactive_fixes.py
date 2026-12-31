"""Interactive admission budgets and orphan worker reaping in process_node."""
import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException
from starlette.testclient import TestClient

from livestack_node.process_node import ProcessNode, create_app


def make_node(**extra):
    cfg = dict(
        host_id="h", node_id="h:asr", kind="polyasr", device_id="h/gpu0",
        port=0, worker_port=1, argv=["/usr/bin/python3", "server.py"], env={},
        default_unit="asr", units=[{"kind": "asr", "footprint": {"vram_bytes": 1}}],
        footprints_file="/nonexistent/fp.jsonl", broker_url="http://broker.test",
        device_busy_check=False, grant_retry_s=0,
    )
    cfg.update(extra)
    return ProcessNode(cfg)


def _mock_broker_reject(n, payloads):
    class Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"granted": False, "reason": "device held by exclusive job"}

    async def post(url, json=None, headers=None, timeout=None):
        payloads.append(json)
        return Resp()

    n.http.post = post


@pytest.mark.anyio
async def test_explicit_wait_s_zero_is_not_overridden_by_node_default():
    n = make_node(admit_wait_s=20)
    payloads = []
    _mock_broker_reject(n, payloads)
    with pytest.raises(HTTPException):
        await n.begin("asr", wait_s=0)
    assert payloads and "wait_s" not in payloads[0]


@pytest.mark.anyio
async def test_omitted_wait_s_uses_node_admit_wait_s():
    n = make_node(admit_wait_s=20)
    payloads = []
    _mock_broker_reject(n, payloads)
    with pytest.raises(HTTPException):
        await n.begin("asr")
    assert payloads and payloads[0].get("wait_s") == 20


@pytest.mark.anyio
async def test_http_without_wait_header_uses_node_admit_wait_s_and_zero_is_explicit():
    n = make_node(admit_wait_s=20)
    payloads = []
    _mock_broker_reject(n, payloads)
    app = create_app(n)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/v1/audio/transcriptions", content=b"{}")
        assert r.status_code == 503
        r2 = await c.post("/v1/audio/transcriptions", content=b"{}",
                          headers={"x-yakgrid-wait-s": "0"})
        assert r2.status_code == 503
    assert len(payloads) >= 2
    assert payloads[0].get("wait_s") == 20, f"absent header lost node default: {payloads}"
    assert "wait_s" not in payloads[1], f"explicit 0 was overridden: {payloads}"


@pytest.mark.anyio
async def test_ws_start_forwards_caller_admission_budget_header(monkeypatch):
    n = make_node(admit_wait_s=20)
    seen = []

    async def fake_begin(unit, owner=None, wait_s=None, device_lease_ids=None, purpose="real",
                         **_origin):
        seen.append(wait_s)
        raise HTTPException(503, "refused for test")

    monkeypatch.setattr(n, "begin", fake_begin)
    app = create_app(n)
    with TestClient(app) as client:
        with client.websocket_connect("/ws/transcribe", headers={"x-yakgrid-wait-s": "6"}) as ws:
            ws.send_text(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-budget"}))
            for _ in range(5):
                m = ws.receive_json()
                if m.get("type") == "error":
                    break
        with client.websocket_connect("/ws/transcribe") as ws:
            ws.send_text(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-default"}))
            for _ in range(5):
                m = ws.receive_json()
                if m.get("type") == "error":
                    break
    assert 6.0 in seen and None in seen, f"expected explicit 6.0 and omitted None, got {seen}"


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _spawn_listener_script(tmp_path: Path, name: str, port: int) -> subprocess.Popen:
    script = tmp_path / name
    script.write_text(textwrap.dedent(f"""
        import socket, time
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", {port}))
        s.listen()
        while True:
            time.sleep(1)
    """))
    proc = subprocess.Popen([sys.executable, str(script)], start_new_session=True)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                return proc
        except OSError:
            time.sleep(0.05)
    proc.kill()
    raise RuntimeError("listener script did not bind port")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


@pytest.mark.anyio
async def test_orphan_polyasr_worker_holding_worker_port_is_reaped_before_start(tmp_path, monkeypatch):
    port = _free_port()
    orphan = _spawn_listener_script(tmp_path, "server.py", port)
    try:
        n = make_node(worker_port=port, argv=[sys.executable, str(tmp_path / "server.py")],
                      start_timeout=1)
        reaped = await n._reap_orphan_worker()
        assert orphan.pid in reaped
        deadline = time.monotonic() + 5
        while _alive(orphan.pid) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        # Zombie reaping by init can lag a moment; check port is bindable again.
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", port))
        s.close()
    finally:
        if _alive(orphan.pid):
            try:
                os.killpg(orphan.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        orphan.wait(timeout=5)


@pytest.mark.anyio
async def test_foreign_listener_on_worker_port_is_never_killed(tmp_path):
    port = _free_port()
    foreign = _spawn_listener_script(tmp_path, "other_app.py", port)
    try:
        n = make_node(worker_port=port, argv=[sys.executable, str(tmp_path / "server.py")])
        with pytest.raises(RuntimeError):
            await n._reap_orphan_worker()
        assert _alive(foreign.pid), "reaper must never kill a non-polyasr foreign process"
    finally:
        os.killpg(foreign.pid, signal.SIGKILL)
        foreign.wait(timeout=5)


@pytest.mark.anyio
async def test_facade_warm_load_records_cold_start_sample_for_unit(monkeypatch):
    n = make_node()
    monkeypatch.setattr(n, "_start", lambda *a, **kw: asyncio.sleep(0))

    async def fake_request(method, path, **kw):
        return {"resident": ["asr"]}

    monkeypatch.setattr(n, "_request", fake_request)
    assert n.cold_start_s() == {}
    await n.warm("asr")
    cs = n.cold_start_s()
    assert "asr" in cs and cs["asr"]["sample_count"] == 1 and cs["asr"]["value"] >= 0
