"""Streaming ASR through the router (/ws/transcribe): placement before the
session is committed, replay of the client's audio on failover, and native
streaming as a preference (openspec yakgrid-speech-routing). Real sockets."""
import asyncio
import importlib.util
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

websockets = pytest.importorskip("websockets")
uvicorn = pytest.importorskip("uvicorn")
from websockets.asyncio.server import serve  # noqa: E402
from websockets.exceptions import ConnectionClosed  # noqa: E402
from websockets.asyncio.client import connect  # noqa: E402

HERE = Path(__file__).resolve().parents[1] / "examples" / "yakgrid-llm"
sys.path.insert(0, str(HERE))
import fleet_route  # noqa: E402
from yakgrid_router_servers import router_servers, run_client  # noqa: E402, F401


@pytest.fixture(scope="module")
def router():
    os.environ.setdefault("YAKGRID_ROUTER_ID", "test-router")
    spec = importlib.util.spec_from_file_location("yakgrid_router_ws_under_test", HERE / "router.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["yakgrid_router_ws_under_test"] = module
    spec.loader.exec_module(module)
    return module


class FakeNode:
    def __init__(self, lp, mode="ok"):
        self.got, self.mode, self.starts, self.closed = [], mode, 0, 0

        async def handler(ws):
            try:
                await serve_one(ws)
            finally:
                self.closed += 1

        async def serve_one(ws):
            async for m in ws:
                self.got.append(m)
                if isinstance(m, str) and json.loads(m).get("type") == "stop" and self.mode == "full":
                    d = json.loads(m)
                    await ws.send(json.dumps({"type": "final", "sessionId": d.get("sessionId") or "s",
                                              "stopId": d.get("stopId") or "st", "text": "served-final",
                                              "recognizedThroughSeq": d.get("finalCapturedSeq") or 1}))
                    await ws.send(json.dumps({"type": "done", "sessionId": d.get("sessionId") or "s",
                                              "stopId": d.get("stopId") or "st"}))
                elif isinstance(m, str) and json.loads(m).get("type") == "start":
                    self.starts += 1
                    await ws.send(json.dumps({"type": "started", "protocol": 1, "sessionId": "s", "ackSeq": -1}))
                    if self.mode == "loading":
                        # a cold admission: the node's own warming notes (with extras a client must not see)
                        for i in range(3):
                            await asyncio.sleep(0.3)
                            await ws.send(json.dumps({"type": "warming", "sessionId": "s", "elapsedMs": 300 * (i + 1),
                                                      "expectedMs": 15000, "engine": "ENGINE-ID-7f3a"}))
                        continue
                    if self.mode == "busy":
                        await ws.send(json.dumps({"type": "error", "error": "YakGrid did not grant this device: held by image"}))
                        await ws.close(code=1013, reason="busy")
                        return
                elif isinstance(m, bytes) and self.mode == "ack_then_refuse":
                    # A process-node facade reads while it admits: it acks the audio into
                    # its resume cache, then the admission is refused (the device is full)
                    # and it closes 1013. Seen 2026-12-03/04 on zz-tower0.
                    await ws.send(json.dumps({"type": "ack", "protocol": 1, "sessionId": "s", "ackSeq": 0}))
                    await asyncio.sleep(0.1)
                    await ws.close(code=1013, reason="YakGrid inference unavailable; retry")
                    return
                elif isinstance(m, bytes) and self.mode == "final_then_1013":
                    await ws.send(json.dumps({"type": "final", "sessionId": "s", "stopId": "x", "text": "t",
                                              "recognizedThroughSeq": 0}))
                    await ws.send(json.dumps({"type": "done", "sessionId": "s", "stopId": "x"}))
                    await ws.close(code=1013, reason="YakGrid inference unavailable: ConnectionClosedError")
                    return
                elif isinstance(m, bytes) and self.mode == "errlate":
                    await ws.send(json.dumps({"type": "partial", "text": "x"}))
                    await ws.send(json.dumps({"type": "error", "error": "engine ENGINE-ID-7f3a on gpu-host-secret.internal OOM"}))
                    await ws.close(code=1011, reason="gpu-host-secret.internal crashed")
                    return
                elif isinstance(m, bytes) and self.mode == "leaky":
                    # seeded leaks: extra fields on every frame type, a typeless exception frame,
                    # a frame of an unknown type, a binary frame
                    await ws.send(b"BIN-ENGINE-ID-7f3a")
                    await ws.send(json.dumps({"type": "gpu-status", "gpu": "GPU-SECRET-0"}))
                    await ws.send(json.dumps({"type": "partial", "partial": "hi", "delta": "hi", "sessionId": "s",
                                              "engine": "ENGINE-ID-7f3a", "host": "gpu-host-secret.internal"}))
                    await ws.send(json.dumps({"type": "final", "sessionId": "s", "stopId": "x", "text": "hi",
                                              "recognizedThroughSeq": 3, "model": "MODEL-SECRET-large", "gpu": "GPU-SECRET-0"}))
                    await ws.send(json.dumps({"error": "weights at /models/MODEL-SECRET-large missing"}))
                    await ws.send(json.dumps({"type": "done", "sessionId": "s", "stopId": "x", "device": "GPU-SECRET-0"}))
                elif isinstance(m, bytes) and self.mode in ("ok", "full"):
                    await ws.send(json.dumps({"type": "partial", "text": "SECRET-TRANSCRIPT", "from": self.port}))

        self.srv = lp.run(self._start(handler))
        self.port = self.srv.sockets[0].getsockname()[1]

    async def _start(self, handler):
        return await serve(handler, "127.0.0.1", 0)

    def row(self, streaming="native", in_flight=0, resident=True, first_speaker=False):
        if first_speaker:
            return {**self.row(streaming, in_flight, resident), "kinds": ["polyasr_first_speaker"],
                    "units": [{"kind": "asr_first_speaker", "resident": resident}]}
        return {"peer": f"http://127.0.0.1:{self.port}/livestack", "state": "fresh", "ready": True,
                "kinds": ["polyasr"], "region": "na", "detail": "x", "load": {"in_flight": in_flight},
                "inventory": {"asr": {"streaming": streaming}},
                "units": [{"kind": "asr", "resident": resident}]}


@pytest.fixture
def world(router, monkeypatch, router_servers):

    def build(*specs):
        view = {"generated_at": time.time(), "hosts": {}}
        mine = []
        for i, (mode, row) in enumerate(specs):
            n = FakeNode(router_servers, mode)
            router_servers.nodes.append(n)
            mine.append(n)
            view["hosts"][f"h{i}"] = {"nodes": [n.row(**row)]}
        monkeypatch.setattr(router, "FLEET_URL", "http://fleet.invalid:8801")
        monkeypatch.setattr(fleet_route, "fleet_view", lambda url, *a, **k: view)
        monkeypatch.setattr(fleet_route, "mark_busy", lambda *a: None)
        monkeypatch.setattr(router, "_PRINCIPALS", None)
        cfg = uvicorn.Config(router.app, host="127.0.0.1", port=0, log_level="warning", loop="asyncio")
        srv = uvicorn.Server(cfg)
        port = router_servers.run(router_servers.start(srv))
        return f"ws://127.0.0.1:{port}/ws/transcribe", mine

    return build


START = json.dumps({"type": "start", "protocol": 1, "sessionId": "s"})


async def _dictate(url, audio=b"\x00" * 64, wait=3.0, start=None):
    out = []
    async with connect(url) as ws:
        await ws.send(start or START)
        out.append(json.loads(await asyncio.wait_for(ws.recv(), wait)))      # the client's ack
        try:
            await ws.send(audio)
        except ConnectionClosed as closed:
            # Refusal can beat the first chunk. Its public error must still
            # be readable below, and the tests assert it and its request id.
            assert closed.rcvd is not None and closed.rcvd.code == 1013
        try:
            while True:
                out.append(json.loads(await asyncio.wait_for(ws.recv(), wait)))
                if out[-1]["type"] in ("partial", "error"):
                    break
        except Exception as e:
            out.append({"type": "closed", "why": repr(e)[:80]})
    return out


def test_a_session_refused_after_its_ack_fails_over_and_the_audio_is_replayed(world):
    url, (busy, ok) = world(("busy", {"in_flight": 0}), ("ok", {"in_flight": 1}))
    frames = run_client(_dictate(url))
    types = [f["type"] for f in frames]
    assert types[0] == "started" and "partial" in types and "error" not in types
    assert types.count("started") == 1                     # the second node's ack was swallowed
    assert busy.starts == 1 and ok.starts == 1
    assert ok.got[1] == b"\x00" * 64                         # audio replayed to the node that served it


def test_an_ack_is_not_admission_so_a_refusal_after_it_fails_over_with_the_audio(world):
    # Before 2026-12-04 the router committed on the first ack, so a facade that acked
    # while admitting and was then refused ended the session ("upstream closed after
    # commit"): the phone saw its stream drop and called the engine offline.
    url, (refusing, ok) = world(("ack_then_refuse", {"in_flight": 0}), ("ok", {"in_flight": 1}))
    frames = run_client(_dictate(url))
    types = [f["type"] for f in frames]
    assert "partial" in types and "error" not in types and "closed" not in types, frames
    assert refusing.starts == 1 and ok.starts == 1
    assert ok.got[1] == b"\x00" * 64                        # the acked audio was replayed
    acks = [f["ackSeq"] for f in frames if f["type"] == "ack"]
    assert acks == sorted(set(acks)), acks                  # acks stay monotonic across the failover


def test_every_provider_refusing_ends_in_a_generic_error_frame_and_the_log_names_each_try(world, capfd):
    url, nodes = world(("busy", {"in_flight": 0}), ("busy", {"in_flight": 1}))
    start = json.dumps({"type": "start", "protocol": 1, "sessionId": "s"})
    frames = run_client(_dictate(url))
    err = [f for f in frames if f["type"] == "error"][-1]
    assert err["error"] == "unavailable" and err["retryAfterS"] == 30 and err["requestId"]
    assert "attempts" not in err and "did not grant" not in json.dumps(frames)
    assert [n.starts for n in nodes] == [1, 1]
    logged = [json.loads(l) for l in capfd.readouterr().out.splitlines() if "router_public_error" in l]
    assert logged[-1]["request_id"] == err["requestId"] and "did not grant" in logged[-1]["detail"]


def test_each_placement_logs_the_session_and_engine_chosen_and_nothing_else(world, capfd):
    url, (node,) = world(("ok", {"resident": True}))
    frames = _frame_times(url)
    assert "partial" in [f["type"] for f, _ in frames]
    logged = [json.loads(l) for l in capfd.readouterr().out.splitlines() if "router_engine_chosen" in l]
    assert len(logged) == 1
    row = logged[0]
    assert row["session_id"] == "s" and row["request_id"] and row["engine_id"] and row["attempt"] == 1
    assert set(row) == {"event", "router_id", "request_id", "session_id", "target", "engine_id",
                        "host_id", "attempt", "fleet_url", "view_age_s", "cold"}
    assert row["cold"] is False and row["fleet_url"]            # no audio, no transcript, no secrets


def test_a_failover_logs_one_engine_line_per_attempt(world, capfd):
    url, _ = world(("busy", {"in_flight": 0}), ("ok", {"in_flight": 1}))
    _frame_times(url)
    logged = [json.loads(l) for l in capfd.readouterr().out.splitlines() if "router_engine_chosen" in l]
    assert [r["attempt"] for r in logged] == [1, 2] and logged[0]["target"] != logged[1]["target"]


def test_the_close_carries_a_generic_code_and_reason_only(world):
    url, nodes = world(("busy", {"in_flight": 0}))

    async def go():
        async with connect(url) as ws:
            await ws.send(START)
            try:
                while True:
                    await asyncio.wait_for(ws.recv(), 3)
            except Exception as e:
                return e

    closed = run_client(go())
    assert closed.rcvd.code == 1013 and closed.rcvd.reason == "unavailable"
    for leak in ("did not grant", "busy", "127.0.0.1", str(nodes[0].port)):
        assert leak not in closed.rcvd.reason


def test_a_node_error_frame_and_close_after_admission_are_scrubbed(world):
    url, (node,) = world(("errlate", {}))

    async def go():
        seen, closed = [], None
        async with connect(url) as ws:
            await ws.send(START)
            await ws.send(b"\x00" * 8)
            try:
                while True:
                    seen.append(await asyncio.wait_for(ws.recv(), 3))
            except Exception as e:
                closed = e
        return seen, closed

    seen, closed = run_client(go())
    blob = json.dumps(seen) + str(getattr(closed, "rcvd", ""))
    types = [json.loads(m).get("type") for m in seen]
    assert "partial" in types and types[-1] == "error"               # committed, then failed
    assert json.loads(seen[-1])["error"] == "unavailable"
    for leak in ("ENGINE-ID-7f3a", "gpu-host-secret.internal", "OOM"):
        assert leak not in blob, leak
    assert closed.rcvd.code == 1011 and closed.rcvd.reason == "unavailable"


def test_native_streaming_is_not_preferred_by_speech_router(world, router, monkeypatch):
    # Proximity/load ordering alone: speech WS never passes an asr.streaming=native bias.
    assert router.WS_DEFAULT_PREFER == []
    seen_prefer = []
    real_choose = fleet_route.choose

    def spy_choose(view, require, prefer, *a, **kw):
        seen_prefer.append(prefer)
        return real_choose(view, require, prefer, *a, **kw)

    monkeypatch.setattr(router.fr, "choose", spy_choose)
    url, (syn, nat) = world(("ok", {"streaming": "synthetic"}), ("ok", {"streaming": "native"}))
    frames = run_client(_dictate(url))
    assert any(f["type"] == "partial" for f in frames)
    assert seen_prefer and all(p == [] for p in seen_prefer), seen_prefer
    # Synthetic-only fleet still serves.
    url, (only,) = world(("ok", {"streaming": "synthetic"}))
    assert any(f["type"] == "partial" for f in run_client(_dictate(url))) and any(isinstance(m, bytes) for m in only.got)


def test_the_decision_log_holds_features_and_outcomes_never_audio_transcript_or_context(world, router, monkeypatch, tmp_path):
    """Privacy: what the router logs about a dictation is which node, why, how long.
    Audio, the transcript the node returned and the `context` string (pane names,
    recent turns) must appear in NO log row, with a failover so attempts/causes
    are exercised too. Checked on the real bounded log file, not a fake."""
    from livestack_node import placement
    from livestack_node.demand_log import demand_log_from_env
    monkeypatch.setenv("YAKGRID_DEMAND_LOG_DIR", str(tmp_path))
    monkeypatch.setenv("YAKGRID_DEMAND_LOG_AGE_DAYS", "1")
    log = demand_log_from_env("placement")
    placement.set_decision_log(log)
    routes = demand_log_from_env("routes")
    monkeypatch.setattr(router, "ROUTES", routes)
    try:
        url, (busy, ok) = world(("busy", {"in_flight": 0}), ("ok", {"in_flight": 1}))
        start = json.dumps({"type": "start", "protocol": 1, "sessionId": "s",
                            "context": "SECRET-CONTEXT /home/me/private-pane"})
        frames = run_client(_dictate(url, audio=b"SECRET-AUDIO" * 8, start=start))
        assert any(f["type"] == "partial" for f in frames)       # the dictation really flowed
        placement.record_outcome("x", target="t", success=True, first_byte_ms=1.0)
        log.flush()
        routes.flush()
        text = b"".join(p.read_bytes() for p in tmp_path.glob("*.jsonl*"))
        assert b"placement" in text or text                       # the instrument wrote something
        assert b'"event": "decision"' in text or b'"event":"decision"' in text
        for secret in (b"SECRET-AUDIO", b"SECRET-TRANSCRIPT", b"SECRET-CONTEXT", b"private-pane"):
            assert secret not in text, secret
        # positive control: the sentinels did reach the nodes, so absence is meaningful
        assert any(b"SECRET-AUDIO" in m for m in ok.got if isinstance(m, bytes))
    finally:
        placement.set_decision_log(None)


def test_frames_are_whitelisted_per_type_so_node_extras_never_reach_the_client(world):
    url, (node,) = world(("leaky", {}))

    async def go():
        seen = []
        async with connect(url) as ws:
            await ws.send(START)
            await ws.send(b"\x00" * 8)
            try:
                while True:
                    seen.append(await asyncio.wait_for(ws.recv(), 1.5))
            except Exception:
                pass
        return seen

    seen = run_client(go())
    blob = json.dumps([m if isinstance(m, str) else "<bytes>" for m in seen])
    frames = [json.loads(m) for m in seen]
    for leak in ("ENGINE-ID-7f3a", "gpu-host-secret", "MODEL-SECRET", "GPU-SECRET", "/models", "gpu-status"):
        assert leak not in blob, leak
    # positive control: the protocol fields survive, so the whitelist is not simply dropping everything
    by = {f["type"]: f for f in frames}
    assert by["partial"] == {"type": "partial", "sessionId": "s", "partial": "hi", "delta": "hi"}
    assert by["final"] == {"type": "final", "sessionId": "s", "stopId": "x", "text": "hi", "recognizedThroughSeq": 3}
    assert by["done"] == {"type": "done", "sessionId": "s", "stopId": "x"}
    assert by["error"]["error"] == "unavailable"                     # the typeless exception frame


def _frame_times(url, wait=4.0, until=("partial", "error")):
    """(frame, seconds since start) for each frame until one of `until` arrives."""
    async def go():
        out, t0 = [], time.time()
        async with connect(url) as ws:
            await ws.send(START)
            await ws.send(b"\x00" * 64)
            try:
                while True:
                    f = json.loads(await asyncio.wait_for(ws.recv(), wait))
                    out.append((f, time.time() - t0))
                    if f["type"] in until:
                        break
            except Exception:
                pass
        return out
    return run_client(go())


def test_a_cold_provider_gets_a_router_warming_frame_before_started(world):
    url, (node,) = world(("ok", {"resident": False}))
    frames = _frame_times(url)
    types = [f["type"] for f, _ in frames]
    assert types[:2] == ["warming", "started"] and "partial" in types
    warming, at = frames[0]
    assert at < 1.0
    assert warming["protocol"] == 1 and warming["sessionId"] == "s" and isinstance(warming["elapsedMs"], int)
    assert set(warming) <= {"type", "protocol", "sessionId", "elapsedMs", "expectedMs"}


def test_a_warm_provider_gets_no_router_warming_frame(world):
    url, (node,) = world(("ok", {"resident": True}))
    assert "warming" not in [f["type"] for f, _ in _frame_times(url)]


def test_a_replacement_after_a_refusal_says_warming_even_when_the_next_provider_ranks_warm(world):
    url, (busy, ok) = world(("busy", {"in_flight": 0}), ("ok", {"in_flight": 1}))
    types = [f["type"] for f, _ in _frame_times(url)]
    assert types.count("started") == 1 and types.count("warming") == 1
    assert types.index("started") < types.index("warming") < types.index("partial")


def test_a_node_warming_frame_keeps_its_timing_and_loses_everything_else(world):
    url, (node,) = world(("loading", {"resident": True}))
    frames = [f for f, _ in _frame_times(url, wait=2.0, until=("error",))]
    warm = [f for f in frames if f["type"] == "warming"]
    assert warm and warm[-1] == {"type": "warming", "sessionId": "s", "elapsedMs": 900, "expectedMs": 15000}
    assert "ENGINE-ID-7f3a" not in json.dumps(frames)


def _warm_hint(url, **kw):
    import httpx
    base = url.replace("ws://", "http://").rsplit("/ws/", 1)[0]
    return httpx.post(base + "/v1/audio/warm", **kw)


def test_the_warm_hint_starts_a_short_session_on_the_likely_provider_then_lets_go(world, router):
    router._prewarm_last.clear()
    url, (node,) = world(("loading", {"resident": False}))
    r = _warm_hint(url, headers={"authorization": "Bearer x"})
    assert r.status_code == 202 and r.json()["status"] == "accepted" and r.json()["request_id"]
    deadline = time.time() + 8
    while node.closed == 0 and time.time() < deadline:
        time.sleep(0.1)
    assert node.starts == 1 and node.closed == 1          # asked once, then released
    assert json.loads(node.got[0])["sessionId"].startswith("warm-")
    # asked again inside the cooldown: no second session, same opaque answer
    assert _warm_hint(url, headers={"authorization": "Bearer x"}).status_code == 202
    time.sleep(0.5)
    assert node.starts == 1


def test_the_warm_hint_needs_a_credential_and_never_names_the_fleet(world, router):
    router._prewarm_last.clear()
    url, (node,) = world(("ok", {}))
    r = _warm_hint(url)
    assert r.status_code == 401 and node.starts == 0
    ok = _warm_hint(url, headers={"authorization": "Bearer x"})
    assert ok.status_code == 202 and set(ok.json()) == {"status", "request_id"}


def test_a_refused_session_leaves_its_real_cause_in_the_route_log_keyed_by_the_request_id(world, router, monkeypatch, tmp_path):
    """The client gets the generic frame + request id; the ROUTE log (bounded
    JsonlLedger, the hub's join source for asr_outcomes.cause) holds the cause
    under that SAME id. Positive: the refused session. Control: a served one."""
    from livestack_node.demand_log import demand_log_from_env
    monkeypatch.setenv("YAKGRID_DEMAND_LOG_DIR", str(tmp_path))
    monkeypatch.setenv("YAKGRID_DEMAND_LOG_AGE_DAYS", "1")
    routes = demand_log_from_env("routes")
    monkeypatch.setattr(router, "ROUTES", routes)
    url, _ = world(("busy", {"in_flight": 0}), ("busy", {"in_flight": 1}))
    frames = run_client(_dictate(url))
    err = [f for f in frames if f["type"] == "error"][-1]
    assert err["error"] == "unavailable" and "cause" not in json.dumps(frames)    # client output unchanged
    url2, _ = world(("ok", {"in_flight": 0}))
    ok_frames = run_client(_dictate(url2))
    assert any(f["type"] == "partial" for f in ok_frames)
    time.sleep(0.2)
    url3, _ = world(("full", {"in_flight": 0}))

    async def dictate_full():
        out = []
        async with connect(url3) as ws:
            await ws.send(START)
            out.append(json.loads(await asyncio.wait_for(ws.recv(), 3)))
            await ws.send(b"\x00" * 64)
            await ws.send(json.dumps({"type": "stop", "sessionId": "s", "stopId": "st-full", "finalCapturedSeq": 1}))
            for _ in range(10):
                out.append(json.loads(await asyncio.wait_for(ws.recv(), 3)))
                if out[-1].get("type") == "done":
                    break
        return out

    full_frames = run_client(dictate_full())
    assert any(f["type"] == "final" for f in full_frames), full_frames
    routes.flush()
    rows = [json.loads(l) for p in tmp_path.glob("routes.jsonl*") for l in p.read_text().splitlines()]
    rows = [r.get("record", r) for r in rows]
    refused = [r for r in rows if r.get("request_id") == err["requestId"]]
    assert len(refused) == 1 and refused[0]["outcome"] == "refused"
    assert refused[0]["cause_code"] == "device_busy" and "grant" in refused[0]["cause"]
    # Partial-only then client disconnect is abandoned, not a served `ok` row.
    assert any(r.get("outcome") == "abandoned" for r in rows), rows
    served = [r for r in rows if r.get("outcome") == "ok" and r.get("http_status") == 101]
    assert served and all(r["cause"] is None and r["cause_code"] is None for r in served)


@pytest.mark.parametrize("mode", ["busy", "final_then_1013"])
def test_a_write_to_a_closed_peer_cannot_hide_queued_frames(world, router, monkeypatch, mode):
    """Force a real close between queued writes while upstream frames remain unread."""
    rows, seen = [], []
    recorded = threading.Event()
    original = router._upstream_ws_connect

    def record(**row):
        rows.append(row)
        recorded.set()

    async def connect_and_pause(url, query, unit=None, **origin):
        up = await original(url, query, unit, **origin)
        send, recv = up.send, up.recv
        closed = False
        attempted = asyncio.Event()

        async def read_after_closed_write():
            # The provider can finish before the server dequeues the audio.
            # Preserve that real response in the socket until the write under
            # test actually fails. The other tests cover a read winning first.
            await asyncio.wait_for(attempted.wait(), 2)
            return await recv()

        async def send_then_wait(message):
            nonlocal closed
            if closed:
                try:
                    await send(message)
                except ConnectionClosed:
                    seen.append("write_after_close")
                    attempted.set()
                    raise
                raise AssertionError("closed socket accepted a write")
            await send(message)
            if mode == "busy" or isinstance(message, bytes):
                # The actual provider sent a start plus refusal, or final plus
                # done. Leave those in the WebSocket's normal receive queue.
                await asyncio.wait_for(up.wait_closed(), 3)
                closed = True

        up.send = send_then_wait
        up.recv = read_after_closed_write
        return up

    monkeypatch.setattr(router, "_upstream_ws_connect", connect_and_pause)
    monkeypatch.setattr(router.ROUTES, "record", record)
    url, (node,) = world((mode, {"in_flight": 0}))

    async def dictate():
        out = []
        async with connect(url) as ws:
            await ws.send(START)
            await ws.send(b"one")
            await ws.send(b"two")
            try:
                while True:
                    out.append(json.loads(await asyncio.wait_for(ws.recv(), 3)))
            except ConnectionClosed as closed:
                return out, closed.rcvd.code

    frames, code = run_client(dictate())
    assert recorded.wait(3) and len(rows) == 1
    assert seen == ["write_after_close"] and node.starts == 1
    assert frames[0]["type"] == "started"
    if mode == "busy":
        err = frames[-1]
        assert code == 1013 and err["type"] == "error" and err["error"] == "unavailable"
        assert "grant" not in json.dumps(frames) and "held by image" not in json.dumps(frames)
        assert rows[0]["request_id"] == err["requestId"]
        assert rows[0]["cause_code"] == "device_busy" and "grant" in rows[0]["cause"]
    else:
        assert code == 1000
        assert [f["type"] for f in frames] == ["started", "final", "done"]
        assert rows[0]["outcome"] == "ok" and rows[0]["cause"] is None


def test_a_close_after_the_final_is_a_served_session_not_a_refusal(world, router, monkeypatch):
    rows = []
    monkeypatch.setattr(router.ROUTES, "record", lambda **row: rows.append(row))
    url, (node,) = world(("final_then_1013", {"in_flight": 0}))

    async def go():
        out = []
        async with connect(url) as ws:
            await ws.send(START)
            out.append(json.loads(await asyncio.wait_for(ws.recv(), 3)))
            await ws.send(b"\x00" * 64)
            try:
                while True:
                    out.append(json.loads(await asyncio.wait_for(ws.recv(), 3)))
            except ConnectionClosed as closed:
                # The actual peer close frame is also available on websockets 13.
                assert closed.rcvd is not None
                return out, closed.rcvd.code
    frames, code = run_client(go())
    assert [f["type"] for f in frames][-2:] == ["final", "done"]
    assert "error" not in [f["type"] for f in frames]
    assert code == 1000
    deadline = time.time() + 3
    while not rows and time.time() < deadline:
        time.sleep(0.05)
    assert rows and rows[-1]["outcome"] == "ok", rows


def test_a_lost_fleet_source_falls_back_to_the_next_and_says_so(router, monkeypatch, capfd):
    views = {"http://primary.invalid:8801": None,
             "http://fallback.invalid:8801": {"generated_at": time.time(), "hosts": {}}}
    monkeypatch.setattr(router, "FLEET_URL", "http://primary.invalid:8801, http://fallback.invalid:8801")
    monkeypatch.setattr(fleet_route, "fleet_view", lambda url, *a, **k: views[url])
    monkeypatch.setattr(router, "_fleet_state", {"active": None, "lost": ()})
    url, view = router._active_view()
    assert url == "http://fallback.invalid:8801" and view is not None
    assert router.ACTIVE_FLEET_URL == url
    out = capfd.readouterr().out
    assert '"router_fleet_source"' in out and '"degraded"' in out and "primary.invalid" in out
    views["http://fallback.invalid:8801"] = None
    assert router._active_view() == (None, None)
    assert '"no_fleet_view"' in capfd.readouterr().out


FIRST_SPEAKER = {"first_speaker": True}


def test_a_first_speaker_engine_is_never_offered_unless_the_router_names_it(world):
    url, (special, plain) = world(("ok", FIRST_SPEAKER), ("ok", {"in_flight": 5}))
    assert run_client(_dictate(url))[1]["type"] == "partial"
    assert (special.starts, plain.starts) == (0, 1)
    url, _ = world(("ok", FIRST_SPEAKER))
    assert run_client(_dictate(url))[0]["type"] == "error"


def test_the_dictation_door_takes_the_first_speaker_engine(world, router, monkeypatch):
    monkeypatch.setattr(router, "DICTATION_KIND", "polyasr_first_speaker")
    url, (plain, special) = world(("ok", {}), ("ok", {"in_flight": 1, **FIRST_SPEAKER}))
    assert run_client(_dictate(url))[1]["type"] == "partial"
    assert (plain.starts, special.starts) == (0, 1)


def test_the_dictation_door_never_uses_an_ordinary_engine(world, router, monkeypatch):
    monkeypatch.setattr(router, "DICTATION_KIND", "polyasr_first_speaker")
    # refused by the only first-speaker engine: an error, not everybody's words
    url, (special, plain) = world(("busy", FIRST_SPEAKER), ("ok", {}))
    assert "error" in [m["type"] for m in run_client(_dictate(url))]
    assert special.starts >= 1 and plain.starts == 0
    # another first-speaker engine still takes over
    url, (busy, free, plain) = world(("busy", FIRST_SPEAKER), ("ok", FIRST_SPEAKER), ("ok", {}))
    assert "partial" in [m["type"] for m in run_client(_dictate(url))]
    assert (free.starts, plain.starts) == (1, 0)
    # none in the fleet at all
    url, (plain,) = world(("ok", {}))
    assert run_client(_dictate(url))[0]["type"] == "error"
    assert plain.starts == 0


@pytest.mark.parametrize("path,first", [("audio/transcriptions", "special"), ("align", "plain")])
def test_batch_dictation_takes_the_same_door_and_alignment_does_not(world, router, monkeypatch, path, first):
    import httpx
    monkeypatch.setattr(router, "DICTATION_KIND", "polyasr_first_speaker")
    url, (special, plain) = world(("ok", FIRST_SPEAKER), ("ok", {}))
    sent = []

    async def send_routed(first, **kw):
        sent.append(first[0])
        raise RuntimeError("stop here")
    monkeypatch.setattr(router.fr, "send_routed", send_routed)
    try:
        httpx.post(url.replace("ws://", "http://").replace("/ws/transcribe", f"/v1/{path}"),
                   files={"file": ("a.wav", b"x")}, timeout=5)
    except httpx.HTTPError:
        pass
    want = special if first == "special" else plain
    assert sent == [f"http://127.0.0.1:{want.port}"]


@pytest.mark.parametrize("arrived,sent", [(None, "cn"), ("na", "na")])
def test_the_node_is_told_the_request_id_and_where_it_entered(router, monkeypatch, arrived, sent):
    import websockets
    seen = {}
    monkeypatch.setattr(router, "REGION", "cn")
    monkeypatch.setattr(router, "_upstream_headers_kwarg", lambda: "additional_headers")
    monkeypatch.setattr(websockets, "connect", lambda url, **kw: seen.update(kw["additional_headers"]))
    router._upstream_ws_connect("ws://n/ws", "", request_id="r-1", client_region=arrived)
    assert seen["x-request-id"] == "r-1"
    assert seen["x-yakgrid-client-region"] == sent, "the first router's region is kept"
