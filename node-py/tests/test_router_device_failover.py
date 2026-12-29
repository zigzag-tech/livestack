"""WS dictation failover across devices vs ports on one physical device."""
import asyncio
import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest

websockets = pytest.importorskip("websockets")
uvicorn = pytest.importorskip("uvicorn")
from websockets.asyncio.server import serve  # noqa: E402
from websockets.asyncio.client import connect  # noqa: E402

HERE = Path(__file__).resolve().parents[1] / "examples" / "harmony-llm"
sys.path.insert(0, str(HERE))
import fleet_route  # noqa: E402
from livestack_node import placement  # noqa: E402
from harmony_router_servers import router_servers, run_client  # noqa: E402, F401


@pytest.fixture(scope="module")
def router():
    spec = importlib.util.spec_from_file_location("harmony_router_device_failover", HERE / "router.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["harmony_router_device_failover"] = module
    spec.loader.exec_module(module)
    return module


class _Node:
    def __init__(self, lp, device_id, mode):
        self.device_id, self.mode, self.starts, self.got = device_id, mode, 0, []

        async def handler(ws):
            async for m in ws:
                self.got.append(m)
                if isinstance(m, str) and json.loads(m).get("type") == "start":
                    self.starts += 1
                    if self.mode == "device_busy":
                        await ws.send(json.dumps({
                            "type": "error",
                            "error": "Harmony did not grant this device: still waiting behind earlier requests",
                        }))
                        await ws.close(code=1013, reason="busy")
                        return
                    if self.mode == "generic_error":
                        await ws.send(json.dumps({"type": "error", "error": "unavailable"}))
                        await ws.close(code=1013, reason="unavailable")
                        return
                    await ws.send(json.dumps({"type": "started", "protocol": 1, "sessionId": "s", "ackSeq": -1}))
                elif isinstance(m, bytes) and self.mode == "ok":
                    await ws.send(json.dumps({"type": "partial", "text": f"ok-{self.port}"}))

        async def _start():
            return await serve(handler, "127.0.0.1", 0)

        self.srv = lp.run(_start())
        self.port = self.srv.sockets[0].getsockname()[1]

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}"

    def row(self):
        return {
            "peer": f"{self.base}/livestack", "state": "fresh", "ready": True,
            "kinds": ["polyasr"], "region": "na", "device_id": self.device_id,
            "load": {"in_flight": 0}, "inventory": {"asr": {"streaming": "native"}},
            "units": [{"kind": "asr_first_speaker", "resident": True}],
        }


def _build(router, monkeypatch, router_servers, specs):
    nodes = [_Node(router_servers, dev, mode) for dev, mode in specs]
    router_servers.nodes.extend(nodes)
    view = {"generated_at": time.time(), "hosts": {f"h{i}": {"nodes": [n.row()]} for i, n in enumerate(nodes)}}
    monkeypatch.setattr(router, "FLEET_URL", "http://fleet.invalid:8801")
    monkeypatch.setattr(router, "DICTATION_KIND", "polyasr_first_speaker")
    monkeypatch.setattr(fleet_route, "fleet_view", lambda url, *a, **k: view)
    monkeypatch.setattr(fleet_route, "_busy_marks", {})
    monkeypatch.setattr(router, "_SESSION_FAILURES", {})
    monkeypatch.setattr(router, "_TARGET_COOLDOWNS", {})
    monkeypatch.setattr(router, "_PRINCIPALS", None)

    order = [n.base for n in nodes]

    def choose_in_order(view_arg, regions, session_id, tried):
        last = {}
        for pref in order:
            ex = list(tried) + [o for o in order if o != pref]
            t, rec = router._choose_dictation(view_arg, regions=regions, exclude=ex)
            last = rec
            if t == pref:
                return t, rec
        return None, last

    monkeypatch.setattr(router, "_choose_speech_target", choose_in_order)
    cfg = uvicorn.Config(router.app, host="127.0.0.1", port=0, log_level="warning", loop="asyncio")
    srv = uvicorn.Server(cfg)
    port = router_servers.run(router_servers.start(srv))
    return f"ws://127.0.0.1:{port}/ws/transcribe", nodes


def test_asr_first_speaker_gets_speech_attempt_budget():
    assert placement.default_attempt_policy("asr_first_speaker")["max_attempts"] == 3


def test_device_refusal_skips_same_device_sibling_ports(router, monkeypatch, router_servers):
    url, nodes = _build(router, monkeypatch, router_servers, [
        ("gpu-1", "device_busy"), ("gpu-1", "ok"), ("gpu-2", "ok"),
    ])

    async def run():
        out = []
        async with connect(url) as ws:
            await ws.send(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-dev"}))
            out.append(json.loads(await asyncio.wait_for(ws.recv(), 5)))
            await ws.send(b"\x00" * 64)
            while True:
                frame = json.loads(await asyncio.wait_for(ws.recv(), 5))
                out.append(frame)
                if frame["type"] in ("partial", "error"):
                    break
        return out

    frames = run_client(run())
    a, a2, b = nodes
    partials = [f for f in frames if f.get("type") == "partial"]
    assert partials and partials[-1]["text"] == f"ok-{b.port}", frames
    assert a.starts == 1
    assert a2.starts == 0
    assert b.starts == 1


def test_non_device_refusal_can_use_same_device_sibling(router, monkeypatch, router_servers):
    url, nodes = _build(router, monkeypatch, router_servers, [
        ("gpu-1", "generic_error"), ("gpu-1", "ok"), ("gpu-2", "ok"),
    ])

    async def run():
        out = []
        async with connect(url) as ws:
            await ws.send(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-nondev"}))
            out.append(json.loads(await asyncio.wait_for(ws.recv(), 5)))
            await ws.send(b"\x00" * 64)
            while True:
                frame = json.loads(await asyncio.wait_for(ws.recv(), 5))
                out.append(frame)
                if frame["type"] in ("partial", "error"):
                    break
        return out

    frames = run_client(run())
    a, a2, b = nodes
    partials = [f for f in frames if f.get("type") == "partial"]
    assert partials and partials[-1]["text"] == f"ok-{a2.port}", frames
    assert a.starts == 1
    assert a2.starts == 1
    assert b.starts == 0


def test_same_device_targets_reads_device_id():
    view = {"hosts": {"h": {"nodes": [
        {"peer": "http://h:1/livestack", "device_id": "d1"},
        {"peer": "http://h:2/livestack", "device_id": "d1"},
        {"peer": "http://h:3/livestack", "device_id": "d2"},
    ]}}}
    router_mod = sys.modules["harmony_router_device_failover"]
    assert router_mod._same_device_targets(view, "http://h:1") == {"http://h:1", "http://h:2"}
