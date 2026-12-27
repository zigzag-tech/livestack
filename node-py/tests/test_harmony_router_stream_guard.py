"""Speech router must escape stalled engines and report only true terminal outcomes."""
import asyncio
import importlib.util
import json
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

websockets = pytest.importorskip("websockets")
uvicorn = pytest.importorskip("uvicorn")
from websockets.asyncio.server import serve  # noqa: E402
from websockets.asyncio.client import connect  # noqa: E402
from websockets.exceptions import ConnectionClosed  # noqa: E402

HERE = Path(__file__).resolve().parents[1] / "examples" / "harmony-llm"
sys.path.insert(0, str(HERE))
import fleet_route  # noqa: E402


@pytest.fixture(scope="module")
def router():
    import os
    prev = os.environ.get("HARMONY_ROUTER_ID")
    os.environ["HARMONY_ROUTER_ID"] = "test-stream-guard-router"
    try:
        spec = importlib.util.spec_from_file_location("harmony_router_stream_guard_under_test", HERE / "router.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules["harmony_router_stream_guard_under_test"] = module
        spec.loader.exec_module(module)
        yield module
    finally:
        if prev is None:
            os.environ.pop("HARMONY_ROUTER_ID", None)
        else:
            os.environ["HARMONY_ROUTER_ID"] = prev


class Loop:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def run(self, coro, timeout=15):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)


class FakeNode:
    def __init__(self, lp, mode="ok"):
        self.got, self.mode, self.starts = [], mode, 0

        async def handler(ws):
            partial_sent = False
            try:
                async for m in ws:
                    self.got.append(m)
                    if isinstance(m, str):
                        d = json.loads(m)
                        typ = d.get("type")
                        if typ == "stop" and self.mode == "unproven_final":
                            sid_v = d.get("sessionId") or "s"
                            await ws.send(json.dumps({"type": "final", "sessionId": sid_v,
                                                      "stopId": d.get("stopId") or "st", "text": "guess only"}))
                            await ws.send(json.dumps({"type": "done", "sessionId": sid_v,
                                                      "stopId": d.get("stopId") or "st"}))
                        elif typ == "start":
                            self.starts += 1
                            await ws.send(json.dumps({"type": "started", "protocol": 1,
                                                      "sessionId": d.get("sessionId") or "s", "ackSeq": -1}))
                        elif typ == "stop" and self.mode == "final_only":
                            await ws.send(json.dumps({"type": "final", "sessionId": d.get("sessionId") or "s",
                                                      "stopId": d.get("stopId") or "st", "text": "complete",
                                                      "recognizedThroughSeq": 1}))
                            await ws.send(json.dumps({"type": "done", "sessionId": d.get("sessionId") or "s",
                                                      "stopId": d.get("stopId") or "st"}))
                        elif typ == "stop" and self.mode == "stall_final":
                            continue  # accept stop and never finalize
                        elif typ == "stop" and self.mode in ("warm_past_stop_then_final", "warm_then_stall_after_stop"):
                            async def finish_after_warm(d=d):
                                sid_v = d.get("sessionId") or "s"
                                st_id = d.get("stopId") or "st"
                                fcs = d.get("finalCapturedSeq") or 1
                                try:
                                    if self.mode == "warm_past_stop_then_final":
                                        for k in range(12):
                                            await asyncio.sleep(0.12)
                                            await ws.send(json.dumps({"type": "warming", "sessionId": sid_v,
                                                                      "elapsedMs": (k + 1) * 120, "expectedMs": 1500}))
                                        await ws.send(json.dumps({"type": "final", "sessionId": sid_v,
                                                                  "stopId": st_id, "text": "warmed-final",
                                                                  "recognizedThroughSeq": fcs}))
                                        await ws.send(json.dumps({"type": "done", "sessionId": sid_v,
                                                                  "stopId": st_id}))
                                    else:
                                        for k in range(2):
                                            await asyncio.sleep(0.1)
                                            await ws.send(json.dumps({"type": "warming", "sessionId": sid_v,
                                                                      "elapsedMs": (k + 1) * 100}))
                                except Exception:
                                    pass
                            asyncio.create_task(finish_after_warm())
                        elif typ == "stop" and self.mode == "slow_final_after_partial":
                            await asyncio.sleep(5.3)
                            sid_v = d.get("sessionId") or "s"
                            await ws.send(json.dumps({"type": "final", "sessionId": sid_v,
                                                      "stopId": d.get("stopId") or "st", "text": "late-but-good",
                                                      "recognizedThroughSeq": 10}))
                            await ws.send(json.dumps({"type": "done", "sessionId": sid_v,
                                                      "stopId": d.get("stopId") or "st"}))
                    elif isinstance(m, bytes) and self.mode == "unproven_final":
                        # handled on stop below so start/audio ordering matches
                        pass
                    elif isinstance(m, bytes):
                        if self.mode == "slow_final_after_partial" and not partial_sent:
                            partial_sent = True
                            await ws.send(json.dumps({"type": "partial", "partial": "p1", "text": "p1"}))
                        elif self.mode == "decoded_trickle_no_partial" and not partial_sent:
                            partial_sent = True

                            async def trickle():
                                k = 0
                                try:
                                    while True:
                                        await asyncio.sleep(0.12)
                                        k += 1
                                        await ws.send(json.dumps({"type": "ack", "ackSeq": min(k, 50),
                                                                  "decodedSeq": k}))
                                except Exception:
                                    pass

                            asyncio.create_task(trickle())
                        elif self.mode in ("partial_only", "stall_final") and not partial_sent:
                            partial_sent = True
                            await ws.send(json.dumps({"type": "partial", "partial": "hello there",
                                                      "text": "hello there"}))
                        elif self.mode == "ok_from_b":
                            await ws.send(json.dumps({"type": "partial", "partial": "from-b", "text": "from-b"}))
                        elif self.mode == "slow_warm" and not partial_sent:
                            partial_sent = True

                            async def emit_cold():
                                for k in range(8):
                                    await asyncio.sleep(0.1)
                                    try:
                                        await ws.send(json.dumps({"type": "warming", "elapsedMs": (k + 1) * 100}))
                                    except Exception:
                                        return
                                await asyncio.sleep(0.2)
                                try:
                                    await ws.send(json.dumps({"type": "partial", "partial": "from-cold-warm",
                                                              "text": "from-cold-warm"}))
                                except Exception:
                                    pass

                            asyncio.create_task(emit_cold())
            except ConnectionClosed:
                pass

        async def _mk():
            return await serve(handler, "127.0.0.1", 0)
        self.srv = lp.run(_mk())
        self.port = self.srv.sockets[0].getsockname()[1]

    def row(self, in_flight=0):
        return {"peer": f"http://127.0.0.1:{self.port}/livestack", "state": "fresh", "ready": True,
                "kinds": ["polyasr"], "region": "cn", "detail": "x", "load": {"in_flight": in_flight},
                "inventory": {"asr": {"streaming": "native"}},
                "units": [{"kind": "asr", "resident": True}]}

    @property
    def target(self):
        return f"http://127.0.0.1:{self.port}"


@pytest.fixture
def world(router, monkeypatch):
    lp = Loop()
    nodes = []
    started = []
    monkeypatch.setattr(router, "PEER_COOLDOWN_URLS", [], raising=False)
    monkeypatch.setattr(router, "PEER_COOLDOWN_TOKEN", "", raising=False)
    monkeypatch.setattr(router, "_TARGET_COOLDOWNS", {}, raising=False)
    monkeypatch.setattr(router, "_SESSION_FAILURES", {}, raising=False)

    def build(*specs):
        view = {"generated_at": time.time(), "hosts": {}}
        mine = []
        for i, (mode, in_flight) in enumerate(specs):
            n = FakeNode(lp, mode)
            nodes.append(n)
            mine.append(n)
            view["hosts"][f"h{i}"] = {"nodes": [n.row(in_flight=in_flight)]}
        monkeypatch.setattr(router, "FLEET_URL", "http://fleet.invalid:8801")
        monkeypatch.setattr(fleet_route, "fleet_view", lambda url, *a, **k: view)
        monkeypatch.setattr(fleet_route, "mark_busy", lambda *a: None)
        monkeypatch.setattr(router, "_PRINCIPALS", None)
        cfg = uvicorn.Config(router.app, host="127.0.0.1", port=0, log_level="warning", loop="asyncio")
        srv = uvicorn.Server(cfg)
        lp.run(_serve(srv, started))
        return f"ws://127.0.0.1:{started[-1]}/ws/transcribe", mine

    yield build
    for n in nodes:
        n.srv.close()


async def _serve(srv, started):
    asyncio.ensure_future(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.02)
    started.append(srv.servers[0].sockets[0].getsockname()[1])


def _spy_outcomes(router, monkeypatch):
    routes = []
    placements = []
    monkeypatch.setattr(router.ROUTES, "record", lambda **kw: routes.append(kw))
    monkeypatch.setattr(router.placement, "record_outcome",
                        lambda *a, **kw: placements.append((a, kw)))
    return routes, placements


def test_partial_without_final_disconnect_is_abandoned_and_not_learned_ok(world, router, monkeypatch):
    routes, placements = _spy_outcomes(router, monkeypatch)
    url, _ = world(("partial_only", 0))

    async def go():
        async with connect(url) as ws:
            await ws.send(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-partial-drop"}))
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), 3))
                if m.get("type") == "started":
                    break
            await ws.send(b"\x00" * 64)
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), 3))
                if m.get("type") == "partial":
                    break
        # give router a moment to process disconnect
        for _ in range(40):
            if routes:
                break
            await asyncio.sleep(0.05)

    Loop().run(go())
    assert routes, "router never recorded a route row"
    assert routes[-1]["outcome"] != "ok", f"partial-only session reported ok: {routes[-1]}"
    assert routes[-1]["outcome"] == "abandoned"
    assert not any(kw.get("success") for _a, kw in placements), placements


def test_final_only_session_is_ok_without_first_partial_ms(world, router, monkeypatch):
    routes, placements = _spy_outcomes(router, monkeypatch)
    url, _ = world(("final_only", 0))

    async def go():
        async with connect(url) as ws:
            await ws.send(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-final-only"}))
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), 3))
                if m.get("type") == "started":
                    break
            await ws.send(b"\x00" * 64)
            await ws.send(json.dumps({"type": "stop", "sessionId": "s-final-only",
                                      "stopId": "st", "finalCapturedSeq": 1}))
            for _ in range(10):
                m = json.loads(await asyncio.wait_for(ws.recv(), 3))
                if m.get("type") == "done":
                    break
        for _ in range(40):
            if routes:
                break
            await asyncio.sleep(0.05)

    Loop().run(go())
    assert routes and routes[-1]["outcome"] == "ok", routes
    succ = [kw for _a, kw in placements if kw.get("success")]
    assert succ and all(kw.get("first_partial_ms") is None for kw in succ), placements


def test_stalled_connected_upstream_fails_over_to_other_engine_and_cools_target(world, router, monkeypatch):
    routes, placements = _spy_outcomes(router, monkeypatch)
    monkeypatch.setattr(router, "SPEECH_PRE_PARTIAL_TIMEOUT_S", 0.4, raising=False)
    monkeypatch.setattr(router, "SPEECH_COLD_ADMISSION_TIMEOUT_S", 4.0, raising=False)
    url, (hang, ok) = world(("hang", 0), ("ok_from_b", 1))

    async def dictate_once(sid):
        got_partial = None
        async with connect(url) as ws:
            await ws.send(json.dumps({"type": "start", "protocol": 1, "sessionId": sid}))
            await ws.send(b"\x00" * 64)
            end = time.monotonic() + 6
            while time.monotonic() < end:
                m = json.loads(await asyncio.wait_for(ws.recv(), max(0.05, end - time.monotonic())))
                if m.get("type") == "partial":
                    got_partial = m.get("partial")
                    break
                if m.get("type") == "error":
                    break
        return got_partial

    p1 = Loop().run(dictate_once("s-stall-a"))
    assert p1 == "from-b", f"stalled upstream did not fail over to alternative: {p1}"
    assert hang.starts >= 1 and ok.starts >= 1
    assert hang.target in router._TARGET_COOLDOWNS, "stalled target not placed on cooldown"

    p2 = Loop().run(dictate_once("s-stall-b-fresh-socket"))
    assert p2 == "from-b"
    assert hang.starts == 1, f"hung engine chosen again on next socket: starts={hang.starts}"


def test_stall_after_stop_records_failure_cooldown_and_generic_close(world, router, monkeypatch):
    routes, placements = _spy_outcomes(router, monkeypatch)
    monkeypatch.setattr(router, "SPEECH_STOP_FINAL_TIMEOUT_S", 0.4, raising=False)
    url, (node,) = world(("stall_final", 0))

    async def go():
        async with connect(url) as ws:
            await ws.send(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-stop-stall"}))
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), 3))
                if m.get("type") == "started":
                    break
            await ws.send(b"\x00" * 64)
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), 3))
                if m.get("type") == "partial":
                    break
            await ws.send(json.dumps({"type": "stop", "sessionId": "s-stop-stall",
                                      "stopId": "st1", "finalCapturedSeq": 1}))
            try:
                while True:
                    await asyncio.wait_for(ws.recv(), 3)
            except ConnectionClosed as closed:
                return closed.rcvd.code if closed.rcvd else None, closed.rcvd.reason if closed.rcvd else ""
        return None, ""

    code, reason = Loop().run(go())
    assert code == 1011 and reason == "unavailable", (code, reason)
    assert node.target in router._TARGET_COOLDOWNS
    for _ in range(30):
        if routes:
            break
        time.sleep(0.05)
    assert routes and all(r["outcome"] != "ok" for r in routes), routes
    assert not any(kw.get("success") for _a, kw in placements), placements


def test_cooldown_endpoint_validates_stores_and_peer_fanout(router, monkeypatch):
    posts = []

    async def fake_post(url, payload):
        posts.append((url, payload))

    monkeypatch.setattr(router, "_post_cooldown_peer", fake_post, raising=False)
    monkeypatch.setattr(router, "PEER_COOLDOWN_URLS", ["http://peer-na:8189"], raising=False)
    monkeypatch.setattr(router, "PEER_COOLDOWN_TOKEN", "", raising=False)

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=router.app),
                                     base_url="http://router.test") as c:
            r = await c.post("/harmony/speech-cooldown", json={
                "target": "http://node-cool:8766", "session_id": "s-cool", "ttl_s": 30,
            })
            assert r.status_code == 200, r.text
            bad = await c.post("/harmony/speech-cooldown", json={"target": "not-a-url"})
            assert bad.status_code == 400
        router.report_target_failure("http://node-stall:8766", "s-cool-2")
        await asyncio.sleep(0.05)

    asyncio.run(go())
    assert "http://node-cool:8766" in router._TARGET_COOLDOWNS
    assert "http://node-cool:8766" in router._SESSION_FAILURES["s-cool"]
    assert "http://node-stall:8766" in router._TARGET_COOLDOWNS
    assert posts and posts[0][0] == "http://peer-na:8189/harmony/speech-cooldown"
    assert posts[0][1]["target"] == "http://node-stall:8766"


def test_speech_router_has_no_native_streaming_preference(router):
    assert router.WS_DEFAULT_PREFER == []


def test_warming_heartbeats_keep_cold_load_alive_past_idle_budget(world, router, monkeypatch):
    monkeypatch.setattr(router, "SPEECH_PRE_PARTIAL_TIMEOUT_S", 0.4, raising=False)
    monkeypatch.setattr(router, "SPEECH_COLD_ADMISSION_TIMEOUT_S", 10.0, raising=False)
    monkeypatch.setattr(router, "SPEECH_ATTEMPT_TIMEOUT_S", 0.5, raising=False)  # legacy short cap ignored
    url, (cold,) = world(("slow_warm", 0))

    async def go():
        async with connect(url) as ws:
            await ws.send(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-slow-warm"}))
            await ws.send(b"\x00" * 64)
            end = time.monotonic() + 4.0
            while time.monotonic() < end:
                m = json.loads(await asyncio.wait_for(ws.recv(), max(0.05, end - time.monotonic())))
                if m.get("type") == "partial":
                    return m.get("partial")
        return None

    assert Loop().run(go()) == "from-cold-warm"
    assert cold.starts == 1, "healthy slow cold load was needlessly re-placed"


def test_partial_seen_stop_final_allowed_past_old_5s_cap(world, router):
    # Client's own coverage deadline is 20s once partials flowed; a 5.3s seal is fine.
    url, _ = world(("slow_final_after_partial", 0))

    async def go():
        async with connect(url) as ws:
            await ws.send(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-slow-seal"}))
            await ws.send(b"\x00" * 64)
            await ws.send(json.dumps({"type": "stop", "sessionId": "s-slow-seal", "stopId": "ss1", "finalCapturedSeq": 1}))
            end = time.monotonic() + 12
            while time.monotonic() < end:
                m = json.loads(await asyncio.wait_for(ws.recv(), max(0.05, end - time.monotonic())))
                if m.get("type") == "final":
                    return m.get("text")
                if m.get("type") == "error":
                    return "ERR:" + str(m.get("error"))
            return None

    assert Loop().run(go()) == "late-but-good"


def test_no_partial_stop_stall_bails_before_client_5s_deadline(world, router, monkeypatch):
    monkeypatch.setattr(router, "SPEECH_NO_PARTIAL_STOP_TIMEOUT_S", 1.0, raising=False)
    url, (node,) = world(("stall_no_partial_final", 0))

    async def go():
        t0 = time.monotonic()
        async with connect(url) as ws:
            await ws.send(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-np-stop"}))
            await ws.send(b"\x00" * 64)
            # send stop immediately after first frame batch
            await ws.send(json.dumps({"type": "stop", "sessionId": "s-np-stop", "stopId": "x", "finalCapturedSeq": 1}))
            try:
                while True:
                    await asyncio.wait_for(ws.recv(), 8)
            except ConnectionClosed:
                return time.monotonic() - t0
        return time.monotonic() - t0

    dt = Loop().run(go())
    assert dt < 2.0, f"router waited {dt:.2f}s on no-partial stop stall (expected ~1s budget)"


def test_decodedseq_trickle_without_partial_hits_no_partial_cap(world, router, monkeypatch):
    monkeypatch.setattr(router, "SPEECH_NO_PARTIAL_MAX_S", 0.8, raising=False)
    monkeypatch.setattr(router, "SPEECH_PRE_PARTIAL_TIMEOUT_S", 20.0, raising=False)
    monkeypatch.setattr(router, "SPEECH_COLD_ADMISSION_TIMEOUT_S", 20.0, raising=False)
    url, (trickler, healthy) = world(("decoded_trickle_no_partial", 0), ("ok_from_b", 1))

    async def go():
        async with connect(url) as ws:
            await ws.send(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-trickle"}))
            for i in range(10):
                await ws.send(b"\x00" * 64)
                await asyncio.sleep(0.05)
            end = time.monotonic() + 4.0
            while time.monotonic() < end:
                try:
                    m = json.loads(await asyncio.wait_for(ws.recv(), max(0.05, end - time.monotonic())))
                except asyncio.TimeoutError:
                    return None
                if m.get("type") == "partial":
                    return m.get("partial")
        return None

    assert Loop().run(go()) == "from-b"


def test_unproven_final_on_v2_client_is_not_recorded_or_learned_as_ok(world, router, monkeypatch):
    routes, placements = _spy_outcomes(router, monkeypatch)
    url, _ = world(("unproven_final", 0))

    async def go():
        async with connect(url) as ws:
            await ws.send(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-unproven",
                                      "control": 2}))
            await ws.send(b"\x00" * 64)
            await ws.send(json.dumps({"type": "stop", "sessionId": "s-unproven",
                                      "stopId": "u1", "finalCapturedSeq": 1}))
            got_final = False
            end = time.monotonic() + 5
            while time.monotonic() < end and not got_final:
                try:
                    m = json.loads(await asyncio.wait_for(ws.recv(), max(0.05, end - time.monotonic())))
                except Exception:
                    break
                if m.get("type") == "final":
                    got_final = True  # wire delivery unchanged; client v2 gate decides recovery
        return got_final

    assert Loop().run(go()) is True
    for _ in range(30):
        if routes:
            break
        time.sleep(0.05)
    assert routes and routes[-1]["outcome"] != "ok", routes
    assert not any(kw.get("success") for _a, kw in placements), placements


def test_warming_heartbeats_past_stop_budget_serve_final_without_cooldown(world, router, monkeypatch):
    monkeypatch.setattr(router, "SPEECH_NO_PARTIAL_STOP_TIMEOUT_S", 0.4, raising=False)
    monkeypatch.setattr(router, "SPEECH_PRE_PARTIAL_TIMEOUT_S", 5.0, raising=False)
    monkeypatch.setattr(router, "SPEECH_NO_PARTIAL_MAX_S", 10.0, raising=False)
    monkeypatch.setattr(router, "SPEECH_COLD_ADMISSION_TIMEOUT_S", 10.0, raising=False)
    posts = []

    async def fake_post(url, payload):
        posts.append((url, payload))

    monkeypatch.setattr(router, "_post_cooldown_peer", fake_post, raising=False)
    monkeypatch.setattr(router, "PEER_COOLDOWN_URLS", ["http://peer-spy:8189"], raising=False)
    monkeypatch.setattr(router, "PEER_COOLDOWN_TOKEN", "", raising=False)
    routes, placements = _spy_outcomes(router, monkeypatch)
    url, (cold,) = world(("warm_past_stop_then_final", 0))

    async def go():
        t_stop = None
        async with connect(url) as ws:
            await ws.send(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-warm-stop"}))
            await ws.send(b"\x00" * 64)
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), 3))
                if m.get("type") == "started":
                    break
            await ws.send(json.dumps({"type": "stop", "sessionId": "s-warm-stop",
                                      "stopId": "st-w", "finalCapturedSeq": 1}))
            t_stop = time.monotonic()
            while time.monotonic() - t_stop < 5.0:
                m = json.loads(await asyncio.wait_for(ws.recv(), 4))
                if m.get("type") == "final":
                    return m.get("text"), time.monotonic() - t_stop
                if m.get("type") == "error":
                    return "ERR:" + str(m.get("error")), time.monotonic() - t_stop
            return None, time.monotonic() - t_stop

    text, dt = Loop().run(go())
    assert text == "warmed-final", (text, dt)
    assert dt > 1.0, f"load supposedly finished before its warming heartbeats: {dt:.2f}s"
    assert cold.starts == 1, "session was re-placed mid-warm"
    assert cold.target not in router._TARGET_COOLDOWNS
    assert not (router._SESSION_FAILURES.get("s-warm-stop") or {}), router._SESSION_FAILURES
    assert posts == [], f"warming load gossiped cooldown to peers: {posts}"
    for _ in range(40):
        if routes:
            break
        time.sleep(0.05)
    assert routes and routes[-1]["outcome"] == "ok" and routes[-1]["cause"] is None, routes
    assert any(kw.get("success") for _a, kw in placements), placements


def test_warm_heartbeats_cease_then_timeout_measures_from_last_beat_and_no_cooldown(world, router, monkeypatch):
    monkeypatch.setattr(router, "SPEECH_NO_PARTIAL_STOP_TIMEOUT_S", 0.4, raising=False)
    monkeypatch.setattr(router, "SPEECH_PRE_PARTIAL_TIMEOUT_S", 10.0, raising=False)
    monkeypatch.setattr(router, "SPEECH_NO_PARTIAL_MAX_S", 10.0, raising=False)
    monkeypatch.setattr(router, "SPEECH_COLD_ADMISSION_TIMEOUT_S", 20.0, raising=False)
    posts = []

    async def fake_post(url, payload):
        posts.append((url, payload))

    monkeypatch.setattr(router, "_post_cooldown_peer", fake_post, raising=False)
    monkeypatch.setattr(router, "PEER_COOLDOWN_URLS", ["http://peer-spy:8189"], raising=False)
    monkeypatch.setattr(router, "PEER_COOLDOWN_TOKEN", "", raising=False)
    url, (cold,) = world(("warm_then_stall_after_stop", 0))

    async def go():
        async with connect(url) as ws:
            await ws.send(json.dumps({"type": "start", "protocol": 1, "sessionId": "s-warm-cease"}))
            await ws.send(b"\x00" * 64)
            while True:
                m = json.loads(await asyncio.wait_for(ws.recv(), 3))
                if m.get("type") == "started":
                    break
            await ws.send(json.dumps({"type": "stop", "sessionId": "s-warm-cease",
                                      "stopId": "st-c", "finalCapturedSeq": 1}))
            t_stop = time.monotonic()
            saw_warming = 0
            try:
                while time.monotonic() - t_stop < 5.0:
                    m = json.loads(await asyncio.wait_for(ws.recv(), 4))
                    if m.get("type") == "warming":
                        saw_warming += 1
                    elif m.get("type") == "error":
                        return "error", time.monotonic() - t_stop, saw_warming
            except ConnectionClosed as closed:
                return f"closed:{closed.rcvd.code if closed.rcvd else '?'}", time.monotonic() - t_stop, saw_warming
        return "timeout-test", time.monotonic() - t_stop, saw_warming

    outcome, dt, saw_warming = Loop().run(go())
    assert outcome in ("error", "closed:1013", "closed:1011"), (outcome, dt, saw_warming)
    # Last upstream heartbeat was ~0.2s after stop; a 0.4s budget from stop_sent_at
    # would have expired at 0.4s, before last-heartbeat silence reached 0.4s (~0.6s).
    assert dt >= 0.5, f"router expired on stale stop clock at {dt:.3f}s after stop"
    assert cold.starts == 1
    assert cold.target not in router._TARGET_COOLDOWNS
    assert not (router._SESSION_FAILURES.get("s-warm-cease") or {}), router._SESSION_FAILURES
    assert posts == [], posts


def test_target_cold_load_ms_reads_measured_kind_telemetry_or_none(router):
    target = "http://10.0.0.9:8767"
    view = {"hosts": {"h": {"nodes": [{
        "peer": target + "/livestack",
        "units": [{"kind": "asr_first_speaker", "resident": False}],
        "load": {"cold_start_s": {"asr_first_speaker": {"value": 19.16, "sample_count": 16}}},
    }]}}}
    assert router._target_cold_load_ms(view, target) == 19160
    assert router._target_cold_load_ms({"hosts": {"h": {"nodes": [{
        "peer": target + "/livestack",
        "units": [{"kind": "asr", "resident": False}],
        "load": {"cold_start_s": {}},
    }]}}}, target) is None
    assert router._target_cold_load_ms({"hosts": {}}, target) is None
