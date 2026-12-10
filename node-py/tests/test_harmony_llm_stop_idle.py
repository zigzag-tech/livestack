"""A stop waits for a running request, never for a connection that only stays open.

zz-whitby 2026-12-10: a restart at idle (nothing in flight) logged "Waiting for connections to close" and stayed there
until systemd killed it ten minutes later; new work was refused the whole time. Through a real uvicorn server.
"""
import importlib.util
import json
import signal
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

pytest.importorskip("uvicorn")
HERE = Path(__file__).resolve().parents[1] / "examples" / "harmony-llm" / "server.py"


@pytest.fixture()
def running(tmp_path, monkeypatch):
    units = tmp_path / "units.json"
    units.write_text(json.dumps([{"name": "u", "model": "m/8b", "port": 8189, "footprint_gb": 8,
                                  "attributes": {"class": "llm"}}]))
    monkeypatch.setenv("HARMONY_LLM_UNITS_FILE", str(units))
    monkeypatch.setenv("HARMONY_LLM_WARM_ON_START", "0")
    monkeypatch.setenv("HARMONY_DEMAND_LOG_DIR", str(tmp_path))
    spec = importlib.util.spec_from_file_location("harmony_llm_server_stop", HERE)
    srv = importlib.util.module_from_spec(spec)
    sys.modules["harmony_llm_server_stop"] = srv
    try:
        spec.loader.exec_module(srv)
    except Exception as e:
        pytest.skip(f"harmony-llm server not importable here: {e}")
    monkeypatch.setattr(srv, "STOP_IDLE_S", 1.0)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    never = threading.Event()

    # A response that never ends, as a watcher's stream is.
    from fastapi.responses import StreamingResponse

    async def forever():
        import asyncio
        yield b"x"
        while not never.is_set():
            await asyncio.sleep(0.05)
        yield b"end"

    srv.app.get("/hang")(lambda: StreamingResponse(forever()))
    server = srv._server(port)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.time() + 15
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started
    hung = urllib.request.urlopen(f"http://127.0.0.1:{port}/hang", timeout=20)
    assert hung.read(1) == b"x"
    yield srv, server, t, hung, never
    never.set()


def test_a_connection_nobody_closes_does_not_hold_the_stop(running):
    _, server, t, _, _ = running
    server.handle_exit(signal.SIGTERM, None)
    t.join(10)
    assert not t.is_alive()


def test_a_request_in_flight_is_waited_for(running):
    srv, server, t, hung, never = running
    srv._busy.acquire()
    server.handle_exit(signal.SIGTERM, None)
    time.sleep(3)
    assert t.is_alive()                     # three times the idle limit, and still serving it
    never.set()
    assert hung.read() == b"end"            # it got its whole answer
    srv._busy.release()
    t.join(10)
    assert not t.is_alive()
