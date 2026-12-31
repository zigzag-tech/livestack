"""First-speaker co-unit selection, lifecycle holds, and router placement resilience.

Uses real loopback HTTP and WebSocket servers; no GPU, broker, or fleet service.
"""
import asyncio
import importlib.util
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from websockets.asyncio.client import connect as ws_connect
from websockets.asyncio.server import serve as ws_serve
from websockets.exceptions import ConnectionClosed

from livestack_node.process_node import ProcessNode, create_app, probe_units

ROOT = Path(__file__).resolve().parents[1]
HERE = ROOT / "examples" / "yakgrid-llm"
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import fleet_route as fr  # noqa: E402

_real_fleet_view = fr.fleet_view
_real_mark_busy = fr.mark_busy
_real_view_age_s = fr.view_age_s


def _load_router(name):
    spec = importlib.util.spec_from_file_location(name, HERE / "router.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def router(monkeypatch):
    module = _load_router("yakgrid_router_co_unit")
    monkeypatch.setattr(module, "DICTATION_KIND", "polyasr_first_speaker")
    monkeypatch.setattr(module, "VIEW_REFRESH_S", 0)
    monkeypatch.setattr(module, "_PRINCIPALS", None)
    monkeypatch.setattr(module, "PEER_COOLDOWN_URLS", [])
    monkeypatch.setattr(module, "_TARGET_COOLDOWNS", {})
    monkeypatch.setattr(module, "_SESSION_FAILURES", {})
    monkeypatch.setattr(module, "ROUTES", SimpleNamespace(record=lambda **kw: None))
    monkeypatch.setattr(fr, "mark_busy", lambda *a, **kw: None)
    monkeypatch.setattr(fr, "mark_cold", lambda *a, **kw: None)
    return module


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _start_uvicorn(app):
    cfg = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error", lifespan="off")
    server = uvicorn.Server(cfg)
    task = asyncio.create_task(server.serve())
    deadline = time.monotonic() + 5
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("uvicorn did not start")
        await asyncio.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, task, f"http://127.0.0.1:{port}"


async def _stop_uvicorn(server, task):
    server.should_exit = True
    try:
        await asyncio.wait_for(task, 5)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        task.cancel()


WORKER_APP_CODE = """
import asyncio, json, os
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import JSONResponse, StreamingResponse

def build_worker_app(state):
    app = FastAPI()
    resident = state["resident"]
    events = state["events"]

    @app.get("/livestack/residence")
    def residence():
        kinds = ["asr", "asr_first_speaker", "align"]
        return {"units": [{"kind": k, "resident": k in resident} for k in kinds],
                "pid": os.getpid()}

    @app.post("/livestack/model/warm")
    async def warm(req: Request):
        d = await req.json()
        resident.add(d["unit"])
        return {"resident": sorted(resident)}

    @app.websocket("/ws/transcribe")
    async def ws(w: WebSocket):
        await w.accept()
        query = str(w.url.query)
        events.append({"ev": "ws_open", "query": query,
                       "header": w.headers.get("x-yakgrid-unit")})
        first = await w.receive()
        if first["type"] == "websocket.disconnect":
            return
        data = json.loads(first.get("text") or "{}")
        events.append({"ev": "ws_start", "data": data})
        if "stall=1" in query:
            try:
                while True:
                    m = await w.receive()
                    if m["type"] == "websocket.disconnect":
                        return
            except Exception:
                return
        if "badsetup=1" in query:
            await w.send_json({"type": "error", "error": "worker setup refused"})
            return
        await w.send_json({"type": "started", "sessionId": data.get("sessionId"),
                           "unit_seen": data.get("unit")})
        try:
            while True:
                m = await w.receive()
                if m["type"] == "websocket.disconnect":
                    return
                if m.get("bytes"):
                    await w.send_json({"type": "partial", "text": "ok"})
                elif m.get("text"):
                    d = json.loads(m["text"])
                    if d.get("type") == "stop":
                        await w.send_json({"type": "final", "text": "done"})
                        return
        except Exception:
            pass

    @app.post("/{path:path}")
    async def any_post(path: str, req: Request):
        body = await req.body()
        if path == "trickle":
            async def gen():
                for i in range(20):
                    yield b"chunk-%d" % i
                    await asyncio.sleep(0.05)
            return StreamingResponse(gen(), media_type="application/octet-stream")
        return JSONResponse({"path": path,
                             "header_unit": req.headers.get("x-yakgrid-unit"),
                             "query_unit": req.query_params.get("unit"),
                             "size": len(body)})

    return app
"""


def _start_worker_thread(state):
    ns = {}
    exec(WORKER_APP_CODE, ns)
    app = ns["build_worker_app"](state)
    port = _free_port()
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="off")
    server = uvicorn.Server(cfg)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("worker uvicorn did not start")
        time.sleep(0.02)
    return server, thread, f"http://127.0.0.1:{port}"


@pytest.fixture
def facade_env(tmp_path, monkeypatch):
    state = {"resident": set(), "events": []}
    w_server, w_thread, worker_url = _start_worker_thread(state)
    worker_port = int(worker_url.rsplit(":", 1)[1])
    cfg = dict(host_id="h", node_id="h:asr", kind="polyasr", device_id="h/gpu0",
               port=0, worker_port=worker_port, argv=[sys.executable, "unused.py"],
               env={}, units=[{"kind": "asr", "footprint": {"vram_bytes": 100}},
                              {"kind": "asr_first_speaker", "footprint": {"vram_bytes": 120}},
                              {"kind": "align", "footprint": {"vram_bytes": 50}}],
               default_unit="asr", routes={"/v1/align": "align"},
               idle_seconds=300, start_timeout=5, stop_timeout=2,
               footprints_file=str(tmp_path / "fp.jsonl"),
               announce_brokers=[], device_busy_check=False, backend_setup_timeout_s=5)
    node = ProcessNode(cfg)
    node.process = SimpleNamespace(pid=os.getpid(), returncode=None)
    node.note_measured_hold = lambda: None

    async def stop_noop():
        return None
    node._stop = stop_noop
    asks = []

    async def admit(unit, **kw):
        asks.append(unit)
        return {"granted": True, "device_id": cfg["device_id"]}
    node.admit = admit
    state["asks"] = asks
    state["node"] = node
    state["worker_url"] = worker_url
    try:
        yield state
    finally:
        w_server.should_exit = True
        w_thread.join(5)


async def _facade_stack(state):
    node = state["node"]
    server, task, base = await _start_uvicorn(create_app(node))
    return server, task, base


async def _wait_worker_partial(ws):
    while True:
        m = json.loads(await asyncio.wait_for(ws.recv(), 3))
        if m.get("type") in ("partial", "error", "final"):
            return m


def _unit_rows(res):
    return {u["kind"]: u for u in res["units"]}


def test_facade_http_unit_selection_and_response_lifecycle_holds(facade_env):
    state = facade_env

    async def go():
        server, task, base = await _facade_stack(state)
        try:
            async with httpx.AsyncClient(base_url=base, timeout=5) as c:
                r = await c.post("/v1/audio/transcriptions", content=b"audio",
                                 headers={"X-YakGrid-Unit": "asr_first_speaker"})
                assert r.status_code == 200, r.text
                assert state["asks"][-1] == "asr_first_speaker"
                assert r.json()["header_unit"] == "asr_first_speaker"

                r = await c.post("/v1/audio/transcriptions", content=b"audio")
                assert r.status_code == 200 and state["asks"][-1] == "asr"
                assert r.json()["header_unit"] is None

                r = await c.post("/v1/audio/transcriptions?unit=asr_first_speaker", content=b"audio")
                assert r.status_code == 200 and state["asks"][-1] == "asr_first_speaker"
                assert r.json()["query_unit"] == "asr_first_speaker"

                r = await c.post("/v1/align?unit=bogus", content=b"audio",
                                 headers={"X-YakGrid-Unit": "asr_first_speaker"})
                assert r.status_code == 200 and state["asks"][-1] == "align"

                before = list(state["asks"])
                for kwargs in ({"params": {"unit": "bogus"}}, {"headers": {"X-YakGrid-Unit": "bogus"}}):
                    r = await c.post("/v1/audio/transcriptions", content=b"audio", **kwargs)
                    assert r.status_code == 400 and r.json() == {"error": "unknown_unit", "unit": "bogus"}
                assert state["asks"] == before
                assert not state["node"].holds

                # A streaming response keeps its hold for the ASGI response's lifetime,
                # even though the route handler task has already returned.
                async with c.stream("POST", "/trickle", content=b"x") as resp:
                    it = resp.aiter_raw()
                    assert (await it.__anext__()).startswith(b"chunk")
                    assert state["node"].active >= 1
                    rows = _unit_rows(await state["node"].residence())
                    assert rows["asr"]["busy"] is True
                    assert rows["asr_first_speaker"]["busy"] is False
                deadline = time.monotonic() + 3
                while state["node"].holds and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)
                assert not state["node"].holds
        finally:
            await _stop_uvicorn(server, task)
            await state["node"].http.aclose()
    asyncio.run(go())


def test_facade_ws_unit_precedence_resume_and_unknown_units(facade_env):
    state = facade_env

    async def worker_attached(ws):
        # The facade already sent its own `started` ack and swallows the worker's;
        # the worker's `partial` after our probe byte is the attached signal.
        while True:
            m = json.loads(await asyncio.wait_for(ws.recv(), 3))
            if m.get("type") in ("partial", "error", "final"):
                return m

    async def go():
        server, task, base = await _facade_stack(state)
        ws_base = base.replace("http://", "ws://", 1)
        try:
            events = state["events"]
            # 1. JSON start.unit wins over header and query.
            async with ws_connect(ws_base + "/ws/transcribe?unit=asr",
                                  additional_headers={"X-YakGrid-Unit": "align"}) as ws:
                await ws.send(json.dumps({"type": "start", "protocol": 1,
                                          "sessionId": "s-json", "unit": "asr_first_speaker"}))
                ack = json.loads(await asyncio.wait_for(ws.recv(), 3))
                assert ack["type"] == "started"
                await ws.send(b"\x00" * 8)
                assert (await worker_attached(ws))["type"] == "partial"
                await asyncio.sleep(0.05)
            assert state["asks"][-1] == "asr_first_speaker"
            st = [e for e in events if e["ev"] == "ws_start"][-1]
            assert st["data"]["unit"] == "asr_first_speaker" and st["data"]["sessionId"] == "s-json"
            opens = [e for e in events if e["ev"] == "ws_open"]
            assert opens[-1]["header"] == "asr_first_speaker"
            assert parse_qs(opens[-1]["query"]).get("unit") == ["asr_first_speaker"]

            # 2. Header-only and query-only variants.
            async with ws_connect(ws_base + "/ws/transcribe",
                                  additional_headers={"X-YakGrid-Unit": "asr_first_speaker"}) as ws:
                await ws.send(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-hdr"}))
                assert json.loads(await asyncio.wait_for(ws.recv(), 3))["type"] == "started"
                await ws.send(b"\x00" * 8)
                assert (await worker_attached(ws))["type"] == "partial"
                assert state["asks"][-1] == "asr_first_speaker"
            assert state["asks"][-1] == "asr_first_speaker"

            async with ws_connect(ws_base + "/ws/transcribe?unit=asr_first_speaker") as ws:
                await ws.send(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-q"}))
                assert json.loads(await asyncio.wait_for(ws.recv(), 3))["type"] == "started"
                await ws.send(b"\x00" * 8)
                assert (await worker_attached(ws))["type"] == "partial"
            assert state["asks"][-1] == "asr_first_speaker"

            # 3. Resume on a fresh socket reuses the original session unit.
            await asyncio.sleep(0.05)
            begin_count = len(state["asks"])
            async with ws_connect(ws_base + "/ws/transcribe") as ws:
                await ws.send(json.dumps({"type": "resume", "protocol": 1, "sessionId": "s-json"}))
                assert json.loads(await asyncio.wait_for(ws.recv(), 3))["type"] == "resumed"
                await ws.send(b"\x00" * 8)
                assert (await worker_attached(ws))["type"] == "partial"
            assert state["asks"][begin_count:] == ["asr_first_speaker"]

            # 4. Mismatched explicit unit on resume -> error + 1008 before admission.
            begin_count = len(state["asks"])
            async with ws_connect(ws_base + "/ws/transcribe") as ws:
                await ws.send(json.dumps({"type": "resume", "protocol": 1,
                                          "sessionId": "s-json", "unit": "asr"}))
                err = json.loads(await asyncio.wait_for(ws.recv(), 3))
                assert err["type"] == "error" and err["error"] == "bad_request"
                with pytest.raises(ConnectionClosed) as caught:
                    await asyncio.wait_for(ws.recv(), 3)
                assert caught.value.rcvd.code == 1008
            assert len(state["asks"]) == begin_count

            # 5. Unknown unit closes 1008 before begin.
            async with ws_connect(ws_base + "/ws/transcribe?unit=bogus") as ws:
                await ws.send(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-bogus"}))
                err = json.loads(await asyncio.wait_for(ws.recv(), 3))
                assert err == {"type": "error", "error": "bad_request",
                               "reason": "unknown_unit", "unit": "bogus", "sessionId": "s-bogus"}
                with pytest.raises(ConnectionClosed) as caught:
                    await asyncio.wait_for(ws.recv(), 3)
                assert caught.value.rcvd.code == 1008
            assert len(state["asks"]) == begin_count
            assert not state["node"].holds
        finally:
            await _stop_uvicorn(server, task)
            await state["node"].http.aclose()
    asyncio.run(go())


def test_facade_stuck_backend_setup_timeout_and_disconnect_release_hold(facade_env):
    state = facade_env
    node = state["node"]
    node.config["backend_setup_timeout_s"] = 0.3

    async def go():
        server, task, base = await _facade_stack(state)
        ws_base = base.replace("http://", "ws://", 1)
        try:
            async with ws_connect(ws_base + "/ws/transcribe?stall=1") as ws:
                await ws.send(json.dumps({"type": "start", "protocol": 1,
                                          "sessionId": "s-timeout", "unit": "asr_first_speaker"}))
                assert json.loads(await asyncio.wait_for(ws.recv(), 3))["type"] == "started"
                await ws.send(b"\x00" * 8)
                with pytest.raises(ConnectionClosed):
                    while True:
                        await asyncio.wait_for(ws.recv(), 3)
            deadline = time.monotonic() + 2
            while (node.holds or node.active) and time.monotonic() < deadline:
                await asyncio.sleep(0.03)
            assert not node.holds and node.active == 0
            rows = _unit_rows(await node.residence())
            assert rows["asr_first_speaker"]["busy"] is False

            # Client disconnect while backend never sends `started` releases before timeout.
            node.config["backend_setup_timeout_s"] = 10.0
            ws = await ws_connect(ws_base + "/ws/transcribe?stall=1")
            await ws.send(json.dumps({"type": "start", "protocol": 1,
                                      "sessionId": "s-gone", "unit": "asr_first_speaker"}))
            assert json.loads(await asyncio.wait_for(ws.recv(), 3))["type"] == "started"
            await ws.send(b"\x00" * 8)
            await asyncio.sleep(0.15)
            assert node.active >= 1
            t0 = time.monotonic()
            await ws.close()
            deadline = time.monotonic() + 2.5
            while node.holds and time.monotonic() < deadline:
                await asyncio.sleep(0.03)
            assert time.monotonic() - t0 < 2.5
            assert not node.holds and node.active == 0
            rows = _unit_rows(await node.residence())
            assert rows["asr_first_speaker"]["busy"] is False
        finally:
            await _stop_uvicorn(server, task)
            await state["node"].http.aclose()
    asyncio.run(go())


def test_per_unit_busy_tracks_holds_leases_and_not_last_error(facade_env):
    node = facade_env["node"]

    async def go():
        t = await node.begin("asr")
        try:
            rows = _unit_rows(await node.residence())
            assert rows["asr"]["busy"] is True and rows["asr_first_speaker"]["busy"] is False
        finally:
            node.finish(t)
        node.last_error = "worker_state_unknown"
        rows = _unit_rows(await node.residence())
        assert rows["asr"]["busy"] is False and rows["asr_first_speaker"]["busy"] is False
        node.leases["lease-fs"] = {"unit": "asr_first_speaker", "deadline": time.monotonic() + 30}
        rows = _unit_rows(await node.residence())
        assert rows["asr_first_speaker"]["busy"] is True and rows["asr"]["busy"] is False
        await node.http.aclose()
    asyncio.run(go())


def test_ws_same_worker_resume_sends_resume_and_pid_change_sends_start(facade_env):
    state = facade_env
    node = state["node"]

    async def go():
        server, task, base = await _facade_stack(state)
        ws_base = base.replace("http://", "ws://", 1)
        try:
            starts = lambda: [e["data"] for e in state["events"] if e["ev"] == "ws_start"]
            async with ws_connect(ws_base + "/ws/transcribe") as ws:
                await ws.send(json.dumps({"type": "start", "protocol": 1,
                                          "sessionId": "s-re", "unit": "asr_first_speaker",
                                          "context": "ctx-1"}))
                assert json.loads(await asyncio.wait_for(ws.recv(), 3))["type"] == "started"
                await ws.send(b"\x00" * 8)
                assert (await _wait_worker_partial(ws))["type"] == "partial"
            deadline = time.monotonic() + 3
            while node.holds and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            session = node.sessions["s-re"]
            assert session["worker_pid"] == node.process.pid
            n0 = len(starts())

            # Same worker pid: worker receives the incoming `resume` frame (with unit).
            async with ws_connect(ws_base + "/ws/transcribe") as ws:
                await ws.send(json.dumps({"type": "resume", "protocol": 1,
                                          "sessionId": "s-re", "recognizedThroughSeq": 3}))
                assert json.loads(await asyncio.wait_for(ws.recv(), 3))["type"] == "resumed"
                await ws.send(b"\x00" * 8)
                assert (await _wait_worker_partial(ws))["type"] == "partial"
            deadline = time.monotonic() + 3
            while len(starts()) == n0 and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            same = starts()[-1]
            assert same["type"] == "resume", same
            assert same["unit"] == "asr_first_speaker" and same["sessionId"] == "s-re"
            assert same.get("recognizedThroughSeq") == 3
            assert len(starts()) == n0 + 1

            # Worker restarted (worker_pid differs): worker receives stored `start` with unit.
            session["worker_pid"] = int(node.process.pid) - 1
            n1 = len(starts())
            async with ws_connect(ws_base + "/ws/transcribe") as ws:
                await ws.send(json.dumps({"type": "resume", "protocol": 1, "sessionId": "s-re"}))
                assert json.loads(await asyncio.wait_for(ws.recv(), 3))["type"] == "resumed"
                await ws.send(b"\x00" * 8)
                assert (await _wait_worker_partial(ws))["type"] == "partial"
            deadline = time.monotonic() + 3
            while len(starts()) == n1 and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            restarted = starts()[-1]
            assert restarted["type"] == "start", restarted
            assert restarted["unit"] == "asr_first_speaker"
            assert restarted["context"] == "ctx-1" and restarted["sessionId"] == "s-re"
            assert len(starts()) == n1 + 1
        finally:
            await _stop_uvicorn(server, task)
            await node.http.aclose()
    asyncio.run(go())


def test_probe_units_auto_adds_declared_footprint_and_off_control(tmp_path):
    footprint = {"vram_bytes": 3456789012, "ram_bytes": 123456}
    probe_payload = ["asr", {"kind": "asr_first_speaker",
                             "attributes": {"first_speaker": True, "task": "fs-asr"},
                             "footprint": footprint}]
    probe_script = "import sys; print(sys.argv[1])"
    base_cfg = dict(host_id="h", node_id="h:asr", kind="polyasr", device_id="h/gpu0",
                    port=0, worker_port=1, argv=[sys.executable, "unused.py"], env={},
                    units=[{"kind": "asr", "footprint": {"vram_bytes": 100}}],
                    default_unit="asr", idle_seconds=60, start_timeout=5, stop_timeout=2,
                    footprints_file=str(tmp_path / "fp.jsonl"), device_busy_check=False)

    cfg = {**base_cfg, "units_probe": [sys.executable, "-c", probe_script, json.dumps(probe_payload)]}
    probed = probe_units(cfg)
    kinds = {u["kind"] for u in probed["units"]}
    assert kinds == {"asr", "asr_first_speaker"}
    node = ProcessNode(probed)
    try:
        row = node.rows["asr_first_speaker"]
        assert row["footprint"] == footprint
        assert row["attributes"]["first_speaker"] is True and row["attributes"]["task"] == "fs-asr"
        assert row["footprint_source"] == "declared"
        assert node.config["default_unit"] == "asr"
    finally:
        asyncio.run(node.http.aclose())

    # Control: probe does not emit the unit (coload off) -> nothing added, default unchanged.
    off_script = "import sys; print(sys.argv[1])"
    off_probe = [sys.executable, "-c", off_script, json.dumps(["asr"])]
    off = probe_units({**base_cfg, "units_probe": off_probe})
    node_off = ProcessNode(off)
    try:
        assert list(node_off.rows) == ["asr"] and node_off.config["default_unit"] == "asr"
    finally:
        asyncio.run(node_off.http.aclose())


def test_non_start_first_frame_unit_and_pending_cleanup_without_task_warnings(facade_env):
    state = facade_env
    node = state["node"]

    async def go():
        loop = asyncio.get_running_loop()
        old_handler = loop.get_exception_handler()
        task_issues = []

        def capture(loop, context):
            msg = str(context.get("message") or "")
            if "Task exception was never retrieved" in msg or "Task was destroyed" in msg:
                task_issues.append(context)
            if old_handler is not None:
                old_handler(loop, context)
            else:
                loop.default_exception_handler(context)

        loop.set_exception_handler(capture)
        server, task, base = await _facade_stack(state)
        ws_base = base.replace("http://", "ws://", 1)
        try:
            # Unknown header/query unit on a non-start first frame -> 1008 before admission.
            begin_count = len(state["asks"])
            async with ws_connect(ws_base + "/ws/transcribe",
                                  additional_headers={"X-YakGrid-Unit": "bogus"}) as ws:
                await ws.send(b"\x00" * 8)
                got_err = None
                with pytest.raises(ConnectionClosed) as caught:
                    for _ in range(5):
                        m = json.loads(await asyncio.wait_for(ws.recv(), 3))
                        if m.get("type") == "error":
                            got_err = m
                assert caught.value.rcvd.code == 1008
                assert got_err and got_err["reason"] == "unknown_unit"
            assert len(state["asks"]) == begin_count
            assert not node.holds

            # Unknown query unit on non-start first frame -> also 1008 before begin.
            async with ws_connect(ws_base + "/ws/transcribe?unit=bogus") as ws:
                await ws.send(b"\x00" * 8)
                with pytest.raises(ConnectionClosed) as caught:
                    while True:
                        await asyncio.wait_for(ws.recv(), 3)
                assert caught.value.rcvd.code == 1008
            assert len(state["asks"]) == begin_count

            # Valid header unit on non-start first frame -> admits that unit.
            ws = await ws_connect(ws_base + "/ws/transcribe",
                                  additional_headers={"X-YakGrid-Unit": "asr_first_speaker"})
            await ws.send(b"\x00" * 8)
            deadline = time.monotonic() + 3
            while (not state["asks"] or state["asks"][-1] != "asr_first_speaker") and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            assert state["asks"] and state["asks"][-1] == "asr_first_speaker"
            await ws.close()
            deadline = time.monotonic() + 3
            while node.holds and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            assert not node.holds

            # Non-`started` backend setup reply: returns before upstream/downstream own `pending`.
            async with ws_connect(ws_base + "/ws/transcribe?badsetup=1") as ws:
                await ws.send(json.dumps({"type": "start", "protocol": 1,
                                          "sessionId": "s-badsetup", "unit": "asr_first_speaker"}))
                assert json.loads(await asyncio.wait_for(ws.recv(), 3))["type"] == "started"
                await ws.send(b"\x00" * 8)
                with pytest.raises(ConnectionClosed):
                    while True:
                        await asyncio.wait_for(ws.recv(), 3)
            deadline = time.monotonic() + 3
            while node.holds and time.monotonic() < deadline:
                await asyncio.sleep(0.03)
            assert not node.holds and node.active == 0

            # Timeout during setup also leaves no running `ws.receive()` task behind.
            node.config["backend_setup_timeout_s"] = 0.2
            async with ws_connect(ws_base + "/ws/transcribe?stall=1") as ws:
                await ws.send(json.dumps({"type": "start", "protocol": 1,
                                          "sessionId": "s-tmo-clean", "unit": "asr_first_speaker"}))
                assert json.loads(await asyncio.wait_for(ws.recv(), 3))["type"] == "started"
                await ws.send(b"\x00" * 8)
                with pytest.raises(ConnectionClosed):
                    while True:
                        await asyncio.wait_for(ws.recv(), 3)
            await asyncio.sleep(0.3)
            assert not node.holds and node.active == 0
            assert task_issues == [], task_issues
        finally:
            loop.set_exception_handler(old_handler)
            await _stop_uvicorn(server, task)
            await node.http.aclose()
    asyncio.run(go())


# --- fleet rank / route overlay / active view ---------------------------------


def _co_unit_node(peer, asr_res=True, fs_res=False):
    return {"peer": peer.rstrip("/") + "/livestack", "state": "fresh", "ready": True,
            "kinds": ["polyasr"], "region": "na", "device_id": peer + "/gpu0",
            "load": {"in_flight": 0},
            "units": [{"kind": "asr", "resident": asr_res, "footprint": {"vram_bytes": 1000}},
                      {"kind": "asr_first_speaker", "resident": fs_res, "footprint": {"vram_bytes": 1000}}]}


def _fs_node(peer, resident=True, in_flight=0):
    return {"peer": peer.rstrip("/") + "/livestack", "state": "fresh", "ready": True,
            "kinds": ["polyasr_first_speaker"], "region": "na", "device_id": peer + "/gpu0",
            "load": {"in_flight": in_flight},
            "units": [{"kind": "asr_first_speaker", "resident": resident,
                       "footprint": {"vram_bytes": 1000}}]}


def test_fleet_rank_first_speaker_unit_selection(router):
    co = _co_unit_node("http://co:8766", asr_res=True, fs_res=False)
    ded = _fs_node("http://ded:8767", resident=True)
    view = {"generated_at": time.time(), "hosts": {"h1": {"nodes": [co]}, "h2": {"nodes": [ded]}}}
    target, rec = fr.choose(view, None, [], "http://self", kind="asr_first_speaker")
    assert target == "http://ded:8767" and rec["expect"] == "warm"
    # Ordinary placement does not target an FS-only node.
    ordinary_target, _ = fr.choose(view, None, [], "http://self", kind="polyasr")
    assert ordinary_target == "http://co:8766"
    only_fs = {"generated_at": time.time(), "hosts": {"h2": {"nodes": [ded]}}}
    assert fr.choose(only_fs, None, [], "http://self", kind="polyasr")[0] is None
    # With only the co-unit node, FS placement can select it as a cold target.
    only_co = {"generated_at": time.time(), "hosts": {"h1": {"nodes": [co]}}}
    target, _ = fr.choose(only_co, None, [], "http://self", kind="asr_first_speaker")
    assert target == "http://co:8766"
    assert router._target_cold(only_co, "http://co:8766", "asr_first_speaker") is True
    assert router._target_cold(only_co, "http://co:8766", "asr") is False
    # A cold FS unit is cold for FS placement even while ordinary asr is warm.
    from livestack_node.fleet_rank import _serves, warm_for
    assert _serves(co, "polyasr_first_speaker") is True
    assert warm_for(co, "asr_first_speaker") is False
    assert _serves(ded, "polyasr") is False


def test_active_view_picks_freshest_and_mark_busy_overlay_expires(router, monkeypatch):
    views = {"http://u1": {"hosts": {}, "tag": 1}, "http://u2": {"hosts": {}, "tag": 2}}
    ages = {"http://u1": 290.0, "http://u2": 5.0}
    logs = []
    monkeypatch.setattr(router, "FLEET_URL", "http://u1, http://u2")
    monkeypatch.setattr(router, "VIEW_STICK_MAX_S", 30.0)
    monkeypatch.setattr(router, "_fleet_state", {"active": None, "lost": ()})
    monkeypatch.setattr(fr, "fleet_view", lambda url, *a, **k: views.get(url))
    monkeypatch.setattr(fr, "view_age_s", lambda url: ages.get(url))
    monkeypatch.setattr(fr, "log_line", lambda line: logs.append(line))
    chosen, view = router._active_view()
    assert chosen == "http://u2" and view["tag"] == 2

    # Primary fresh again -> returns to configured order and stops switching while both fresh.
    ages["http://u1"] = 4.0
    ages["http://u2"] = 1.0
    assert router._active_view()[0] == "http://u1"
    n_logs = len(logs)
    for _ in range(5):
        assert router._active_view()[0] == "http://u1"
    assert len(logs) == n_logs

    # Primary stales past stick horizon -> falls over to fresh secondary, logs once.
    ages["http://u1"] = 45.0
    assert router._active_view()[0] == "http://u2"
    n_logs = len(logs)
    assert router._active_view()[0] == "http://u2"
    assert len(logs) == n_logs

    monkeypatch.setattr(fr, "fleet_view", _real_fleet_view)
    monkeypatch.setattr(fr, "mark_busy", _real_mark_busy)
    monkeypatch.setattr(fr, "view_age_s", _real_view_age_s)
    monkeypatch.setattr(fr, "log_line", lambda *a, **k: None)
    # Overlay on real cache.
    url = "http://fleet-overlay-test"
    target_id = "http://node-overlay:8766"
    node = {"peer": target_id + "/livestack", "ready": True,
            "units": [{"kind": "asr", "resident": True}]}
    cached = {"hosts": {"h": {"nodes": [node]}}}
    stamp = time.time() - 1
    monkeypatch.setattr(fr, "_cache", {url: (stamp, cached)})
    monkeypatch.setattr(fr, "_busy_marks", {})
    monkeypatch.setattr(fr, "_refreshed", {})
    monkeypatch.setattr(fr, "BUSY_MARK_TTL_S", 0.4)
    fr.mark_busy(url, target_id)
    served = fr.fleet_view(url)
    assert served["hosts"]["h"]["nodes"][0]["ready"] is False
    assert served["hosts"]["h"]["nodes"][0]["units"][0]["resident"] is False
    assert cached["hosts"]["h"]["nodes"][0]["ready"] is True
    assert fr._cache[url][0] == stamp
    assert fr.view_age_s(url) < 5
    # TTL expiry restores the unmodified cached row without a refresh.
    import time as _t
    _t.sleep(0.5)
    assert fr.fleet_view(url)["hosts"]["h"]["nodes"][0]["ready"] is True
    # Bounded overlay size.
    for i in range(600):
        fr.mark_busy(url, f"http://n{i}")
    assert len(fr._busy_marks) <= 512


class _Engine:
    """Real upstream WS engine with configurable pre-started silence."""

    def __init__(self, mode="ok"):
        self.mode = mode
        self.starts = 0
        self.got = []
        self.headers = []
        self.paths = []

    async def start(self):
        async def handler(ws):
            req = ws.request
            self.headers.append(dict(req.headers))
            self.paths.append(req.path)
            try:
                async for m in ws:
                    self.got.append(m)
                    if isinstance(m, str) and json.loads(m).get("type") in ("start", "resume"):
                        self.starts += 1
                        if self.mode == "silent":
                            continue
                        await ws.send(json.dumps({"type": "started", "protocol": 1,
                                                  "sessionId": "s", "ackSeq": -1}))
                        if self.mode == "busy":
                            await ws.send(json.dumps({"type": "error", "error": "did not grant this device"}))
                            await ws.close(code=1013)
                            return
                    elif isinstance(m, bytes):
                        await ws.send(json.dumps({"type": "partial", "text": "ok", "sessionId": "s"}))
            except ConnectionClosed:
                pass

        self.srv = await ws_serve(handler, "127.0.0.1", 0)
        self.port = self.srv.sockets[0].getsockname()[1]
        self.base = f"http://127.0.0.1:{self.port}"

    async def stop(self):
        self.srv.close()
        await self.srv.wait_closed()


def _router_view(nodes):
    return {"generated_at": time.time(),
            "hosts": {f"h{i}": {"nodes": [n]} for i, n in enumerate(nodes)}}


@pytest.fixture
def clean_cooldowns(router, monkeypatch):
    monkeypatch.setattr(router, "_TARGET_COOLDOWNS", {})
    monkeypatch.setattr(router, "_SESSION_FAILURES", {})


def test_router_first_speaker_co_unit_and_dedicated_selection(router, clean_cooldowns, monkeypatch):
    async def go():
        ded = _Engine("ok")
        co = _Engine("ok")
        await ded.start()
        await co.start()
        monkeypatch.setattr(router, "FLEET_URL", "http://fleet.invalid:8801")
        try:
            # Warm dedicated FS wins over co-unit with only ordinary asr warm.
            view = _router_view([_co_unit_node(co.base, asr_res=True, fs_res=False),
                                 _fs_node(ded.base, resident=True)])
            monkeypatch.setattr(fr, "fleet_view", lambda url, *a, **k: view)
            server, task, rbase = await _start_uvicorn(router.app)
            try:
                async with ws_connect(rbase.replace("http://", "ws://") + "/ws/transcribe") as ws:
                    await ws.send(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-ded"}))
                    seen = []
                    for _ in range(10):
                        m = json.loads(await asyncio.wait_for(ws.recv(), 3))
                        seen.append(m)
                        if m["type"] == "started":
                            await ws.send(b"\x00" * 8)
                        if m["type"] == "partial":
                            break
                assert ded.starts == 1 and co.starts == 0

                # Dedicated absent: router picks the co-unit FS unit and pins unit on WS + HTTP batch.
                view2 = _router_view([_co_unit_node(co.base, asr_res=True, fs_res=True)])
                monkeypatch.setattr(fr, "fleet_view", lambda url, *a, **k: view2)
                async with ws_connect(rbase.replace("http://", "ws://") + "/ws/transcribe") as ws:
                    await ws.send(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-co"}))
                    for _ in range(10):
                        m = json.loads(await asyncio.wait_for(ws.recv(), 3))
                        if m["type"] == "started":
                            await ws.send(b"\x00" * 8)
                        if m["type"] == "partial":
                            break
                assert co.starts == 1
                assert co.headers[-1].get("x-yakgrid-unit") == "asr_first_speaker"
                assert parse_qs(co.paths[-1].split("?", 1)[1]).get("unit") == ["asr_first_speaker"]
                sent_start = next(json.loads(m) for m in co.got if isinstance(m, str)
                                  and json.loads(m).get("type") == "start")
                assert sent_start["unit"] == "asr_first_speaker" and sent_start["sessionId"] == "s-co"

                # HTTP batch pins x-yakgrid-unit header.
                http_got = []

                async def fake_send_routed(**kw):
                    http_got.append((kw["headers"], kw["params"]))
                    from httpx import Response, ByteStream
                    req = httpx.Request("POST", "http://upstream/v1/audio/transcriptions")
                    return Response(200, stream=ByteStream(b'{"text":"ok"}'), request=req), None
                monkeypatch.setattr(router.fr, "send_routed", fake_send_routed)
                async with httpx.AsyncClient(timeout=5) as c:
                    r = await c.post(rbase + "/v1/audio/transcriptions", files={"file": ("a.wav", b"x")})
                assert r.status_code == 200, r.text
                assert http_got[0][0].get("x-yakgrid-unit") == "asr_first_speaker"
                assert http_got[0][1].get("unit") == "asr_first_speaker"

                # Ordinary DICTATION_KIND never selects an FS-only dedicated node.
                monkeypatch.setattr(router, "DICTATION_KIND", "polyasr")
                only_fs = _router_view([_fs_node(ded.base, resident=True)])
                monkeypatch.setattr(fr, "fleet_view", lambda url, *a, **k: only_fs)
                ded.starts = 0
                async with ws_connect(rbase.replace("http://", "ws://") + "/ws/transcribe") as ws:
                    await ws.send(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-ordinary"}))
                    types = []
                    try:
                        for _ in range(5):
                            m = json.loads(await asyncio.wait_for(ws.recv(), 3))
                            types.append(m["type"])
                    except Exception:
                        pass
                assert "error" in types and ded.starts == 0
            finally:
                await _stop_uvicorn(server, task)
        finally:
            await ded.stop()
            await co.stop()
    asyncio.run(go())


def test_router_cold_warming_immediate_periodic_and_bounded_close(router, clean_cooldowns, monkeypatch):
    async def go():
        cold = _Engine("silent")
        healthy = _Engine("ok")
        await cold.start()
        await healthy.start()
        monkeypatch.setattr(router, "FLEET_URL", "http://fleet.invalid:8801")
        monkeypatch.setattr(router, "SPEECH_COLD_ADMISSION_TIMEOUT_S", 12.0)
        view = _router_view([_co_unit_node(cold.base, asr_res=True, fs_res=False)])
        monkeypatch.setattr(fr, "fleet_view", lambda url, *a, **k: view)
        server, task, rbase = await _start_uvicorn(router.app)
        try:
            t0 = time.monotonic()
            async with ws_connect(rbase.replace("http://", "ws://") + "/ws/transcribe") as ws:
                await ws.send(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-cold"}))
                f1 = json.loads(await asyncio.wait_for(ws.recv(), 1.0))
                t1 = time.monotonic() - t0
                assert f1["type"] == "warming" and t1 < 1.0
                f2 = json.loads(await asyncio.wait_for(ws.recv(), 4.5))
                t2 = time.monotonic() - t0
                assert f2["type"] == "warming", (f2, t2)
                assert 2.5 <= t2 - t1 <= 4.5, (t1, t2)
        finally:
            await _stop_uvicorn(server, task)

        # up.close() hanging cannot stall failover past its 1.5 s bound.
        busy = _Engine("busy")
        good = _Engine("ok")
        await busy.start()
        await good.start()
        view2 = _router_view([
            {**_co_unit_node(busy.base, asr_res=True, fs_res=True), "load": {"in_flight": 0}},
            {**_co_unit_node(good.base, asr_res=True, fs_res=True), "load": {"in_flight": 2}},
        ])
        monkeypatch.setattr(fr, "fleet_view", lambda url, *a, **k: view2)
        monkeypatch.setattr(router, "DICTATION_KIND", "polyasr_first_speaker")
        real_connect = router._upstream_ws_connect
        wrapped = {"done": False}

        class SlowClose:
            def __init__(self, up):
                self._up = up
            def __getattr__(self, name):
                return getattr(self._up, name)
            async def close(self):
                await asyncio.sleep(30)

        def patched(url, query, unit=None):
            cm = real_connect(url, query, unit) if unit else real_connect(url, query)

            async def wrap():
                up = await cm
                if not wrapped["done"] and str(busy.port) in url:
                    wrapped["done"] = True
                    return SlowClose(up)
                return up
            return wrap()

        monkeypatch.setattr(router, "_upstream_ws_connect", patched)
        server, task, rbase = await _start_uvicorn(router.app)
        try:
            ts = time.monotonic()
            async with ws_connect(rbase.replace("http://", "ws://") + "/ws/transcribe") as ws:
                await ws.send(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-slowclose"}))
                got_partial = False
                while time.monotonic() - ts < 8:
                    m = json.loads(await asyncio.wait_for(ws.recv(), 8))
                    if m["type"] == "partial":
                        got_partial = True
                        break
                    if m["type"] == "started":
                        await ws.send(b"\x00" * 8)
            elapsed = time.monotonic() - ts
            assert got_partial and wrapped["done"] and elapsed < 6.5, (got_partial, elapsed)
        finally:
            await _stop_uvicorn(server, task)
            await busy.stop()
            await good.stop()
    asyncio.run(go())


def test_health_failure_logs_throttled_detail_without_leaking_body(router, monkeypatch, capfd):
    monkeypatch.setattr(router, "HEALTH_KIND", "polyasr_first_speaker")
    monkeypatch.setattr(router, "PUBLIC_ALL", True)
    monkeypatch.setattr(router, "FLEET_URL", "http://fleet.invalid:8801")
    busy_fs = _fs_node("http://secret-fs-host.internal:8767", resident=True)
    busy_fs["device_busy"] = "held by secret-job"
    view = _router_view([_co_unit_node("http://secret-host.internal:8766", asr_res=True, fs_res=False),
                         busy_fs])
    view["hosts"]["h0"]["nodes"][0]["units"] = [{"kind": "asr", "resident": True}]
    monkeypatch.setattr(fr, "fleet_view", lambda url, *a, **k: view)
    monkeypatch.setattr(fr, "view_age_s", lambda url: 12.3)
    monkeypatch.setattr(router, "_health_log_state", {"at": 0.0, "sig": None})
    r1 = router.health()
    assert getattr(r1, "status_code", 200) == 503 and b"secret-host" not in r1.body
    assert b"secret" not in r1.body
    out1 = [l for l in capfd.readouterr().out.splitlines() if "router_health_unavailable" in l]
    assert len(out1) == 1
    row = json.loads(out1[0])
    assert row["kind"] == "polyasr_first_speaker" and row["unit_kind"] == "asr_first_speaker"
    assert row["top_reasons"] and "device busy" in row["top_reasons"][0][0]
    assert row["view_ages_s"]["http://fleet.invalid:8801"] == 12.3
    r2 = router.health()
    assert r2.status_code == 503
    assert [l for l in capfd.readouterr().out.splitlines() if "router_health_unavailable" in l] == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX shell script")
def test_deploy_router_script_system_scope_port_and_optional_quiet(tmp_path):
    if shutil.which("bash") is None:
        pytest.skip("bash unavailable")
    src = tmp_path / "src"
    (src / "node-py" / "livestack_node").mkdir(parents=True)
    (src / "node-py" / "examples").mkdir(parents=True)
    (src / "node-py" / "livestack_node" / "x.txt").write_text("1")
    (src / "node-py" / "examples" / "x.txt").write_text("1")
    subprocess.run(["git", "init", "-q", str(src)], check=True)
    subprocess.run(["git", "-C", str(src), "-c", "user.email=t@t", "-c", "user.name=t",
                    "add", "."], check=True)
    subprocess.run(["git", "-C", str(src), "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-qm", "init"], check=True)
    rev = subprocess.check_output(["git", "-C", str(src), "rev-parse", "--short=8", "HEAD"],
                                  text=True).strip()

    base = tmp_path / "deploy"
    base.mkdir()
    env_file = base / "env"
    env_file.write_text("YAKGRID_ROUTER_PORT=18189\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    log = tmp_path / "calls.log"
    for name in ("systemctl", "curl"):
        p = bindir / name
        p.write_text(f'#!/bin/bash\necho "{name} $@" >> "{log}"\n'
                     + ('echo "{\\"revision\\": \\"' + rev + '\\"}"\n' if name == "curl" else "exit 0\n"))
        p.chmod(p.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

    script = HERE / "systemd" / "speech-router" / "deploy-router.sh"
    env = {**os.environ, "PATH": str(bindir) + os.pathsep + os.environ.get("PATH", ""),
           "ROUTER_BASE": str(base), "ROUTER_ENV": str(env_file), "ROUTER_SRC_REPO": str(src),
           "SYSTEM_SCOPE": "1"}
    proc = subprocess.run(["bash", str(script), rev], env=env, capture_output=True,
                          encoding="utf-8", errors="replace", timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    text = log.read_text()
    assert "systemctl --user" not in text
    assert f"systemctl daemon-reload" in text and f"systemctl restart yakgrid-speech-router.service" in text
    assert "http://127.0.0.1:18189/health" in text
    assert "restarting without quiet wait" in proc.stdout
