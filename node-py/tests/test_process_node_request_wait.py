"""The process node honours a caller's `harmony_wait_s` and `X-Harmony-Device-Lease`.

Main's facade had dropped both while the FLUX depth facade's copy kept them, so FLUX could
not run on a main release: a painting asked with harmony_wait_s 3600 was refused at once
whenever the cards were briefly busy, and an image ingress holding device leases could not
admit as their owner."""
import json

import httpx
import pytest

from livestack_node.process_node import ProcessNode, create_app


def node(**extra):
    cfg = dict(host_id="h", node_id="h:1", kind="imagegen", device_id="h/gpu0", port=0,
               worker_port=1, argv=["true"], env={}, default_unit="flux",
               units=[{"kind": "flux", "footprint": {"vram_bytes": 1}}],
               footprints_file="/nonexistent/fp.jsonl", **extra)
    return ProcessNode(cfg)


@pytest.mark.anyio
async def test_the_callers_wait_and_leases_reach_the_broker(monkeypatch):
    n = node(device_lease_owner="harmony-image")
    sent = []

    class Resp:
        def raise_for_status(self): pass
        def json(self): return {"granted": False, "reason": "busy"}

    async def post(url, json=None, headers=None, timeout=None):
        sent.append((json, timeout))
        return Resp()
    monkeypatch.setattr(n.http, "post", post)
    app = create_app(n)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/v1/images/generations", content=json.dumps({"prompt": "x", "harmony_wait_s": 1}),
                         headers={"content-type": "application/json",
                                  "x-harmony-device-lease": json.dumps(["lease-a", "lease-b"])})
    assert r.status_code == 503
    payload, timeout = sent[0]
    assert payload["wait_s"] == 1
    assert payload["device_lease_ids"] == ["lease-a", "lease-b"]
    assert payload["owner"] == "harmony-image"
    assert timeout >= 1


@pytest.mark.anyio
async def test_a_malformed_lease_header_is_a_400_and_no_owner_means_no_leases(monkeypatch):
    app = create_app(node(device_lease_owner="harmony-image"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/v1/images/generations", content=b"{}",
                         headers={"content-type": "application/json",
                                  "x-harmony-device-lease": "not-json"})
    assert r.status_code == 400
    n = node()
    sent = []

    class Resp:
        def raise_for_status(self): pass
        def json(self): return {"granted": False}

    async def post(url, json=None, headers=None, timeout=None):
        sent.append(json)
        return Resp()
    monkeypatch.setattr(n.http, "post", post)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(n)), base_url="http://t") as c:
        await c.post("/v1/images/generations", content=b"{}",
                     headers={"content-type": "application/json", "x-harmony-device-lease": '["a"]'})
    assert "device_lease_ids" not in sent[0]


@pytest.mark.anyio
async def test_the_wait_header_counts_for_a_get_with_no_body(monkeypatch):
    """xc-tower 2026-12-04: a drama3 capabilities GET sent with X-Harmony-Wait-S was refused
    at once behind flash_next's serve grace; the header was not read, only a JSON body."""
    n = node()
    sent = []

    class Resp:
        def raise_for_status(self): pass
        def json(self): return {"granted": False, "reason": "busy"}

    async def post(url, json=None, headers=None, timeout=None):
        sent.append(json)
        return Resp()
    monkeypatch.setattr(n.http, "post", post)
    app = create_app(n)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/v1/tts/capabilities", headers={"x-harmony-wait-s": "2"})
    assert r.status_code == 503
    assert sent[0]["wait_s"] == 2


def test_card_ids_come_from_the_machine_not_the_nodes_name(monkeypatch):
    from livestack_node import process_node
    monkeypatch.setenv("LIVESTACK_MACHINE_ID", "xc-tower-ubuntu")
    monkeypatch.setattr(process_node.subprocess, "run", lambda *a, **k: type(
        "R", (), {"stdout": "GPU-47a5f0db-5be3-6256-3b6f-14f1ff8742d8, 24576, 24000\n"})())
    n = ProcessNode(dict(host_id="xc-tower-ubuntu-polytts-drama3", node_id="x:1", kind="polytts",
                         device_candidates="auto", port=0, worker_port=1, argv=["true"], env={},
                         default_unit="d", units=[{"kind": "d", "footprint": {"vram_bytes": 1}}],
                         footprints_file="/nonexistent/fp.jsonl"))
    assert list(n.cards) == ["xc-tower-ubuntu/4bac2869"]


def speech_node(units):
    cfg = dict(host_id="h", node_id="h:8227", kind="polytts", device_id="h/gpu0", port=0,
               worker_port=1, argv=["true"], env={}, default_unit=units[0]["kind"], units=units,
               footprints_file="/nonexistent/fp.jsonl")
    return ProcessNode(cfg)


@pytest.mark.anyio
async def test_a_take_naming_the_engine_reaches_admission_for_its_unit(monkeypatch):
    """xc-tower 2026-12-04: drama3's facade on main refused every take with 400 'unknown speech
    engine': the take names the engine (drama3), the node's unit is drama3_unconditioned."""
    for units, want in (([{"kind": "drama3_unconditioned", "footprint": {"vram_bytes": 1}}], "drama3_unconditioned"),
                        ([{"kind": "a", "footprint": {"vram_bytes": 1}, "engine": "drama3"},
                          {"kind": "b", "footprint": {"vram_bytes": 1}, "engine": "qwen"}], "a")):
        n = speech_node(units)
        asked = []

        class Resp:
            def raise_for_status(self): pass
            def json(self): return {"granted": False, "reason": "busy"}

        async def post(url, json=None, headers=None, timeout=None):
            asked.append(json)
            return Resp()
        monkeypatch.setattr(n.http, "post", post)
        app = create_app(n)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post("/v1/tts/jobs", content=json.dumps({"engine": "drama3", "jobId": "j", "text": "x"}),
                             headers={"content-type": "application/json"})
        assert r.status_code == 503 and "unknown speech engine" not in r.text, r.text
        assert asked and asked[0]["kind"] == want


@pytest.mark.anyio
async def test_an_engine_no_unit_of_a_many_unit_node_serves_is_still_a_400():
    n = speech_node([{"kind": "qwen", "footprint": {"vram_bytes": 1}},
                     {"kind": "voxcpm", "footprint": {"vram_bytes": 1}}])
    app = create_app(n)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/v1/tts/jobs", content=json.dumps({"engine": "drama3"}),
                         headers={"content-type": "application/json"})
    assert r.status_code == 400 and "unknown speech engine" in r.text


@pytest.mark.anyio
async def test_a_job_status_poll_rides_the_running_worker_without_admission(monkeypatch):
    """The pre-main drama3 facade read managed jobs (status, artifacts, cancel) without asking
    Harmony for room; main asked on every poll, which re-warms an evicted unit."""
    n = speech_node([{"kind": "drama3_unconditioned", "footprint": {"vram_bytes": 1}}])
    asked = []

    async def post(url, json=None, headers=None, timeout=None):
        asked.append(json)
        raise AssertionError("a status read must not be admitted")
    monkeypatch.setattr(n.http, "post", post)
    monkeypatch.setattr(n, "_alive", lambda: True)

    class Streamed:
        status_code = 200
        headers = {"content-type": "application/json"}

        async def aiter_raw(self):
            yield b'{"jobId": "j", "state": "running"}'

        async def aclose(self):
            pass

    async def send(req, stream=True):
        return Streamed()
    monkeypatch.setattr(n.http, "send", send)
    app = create_app(n)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/v1/tts/jobs/j")
    assert r.status_code == 200 and r.json()["state"] == "running" and asked == []
    assert not n.holds


@pytest.mark.anyio
async def test_any_read_rides_a_running_worker_and_a_bad_wait_header_is_a_400(monkeypatch):
    n = speech_node([{"kind": "drama3_unconditioned", "footprint": {"vram_bytes": 1}}])

    async def post(url, json=None, headers=None, timeout=None):
        raise AssertionError("a read must not be admitted while the worker runs")
    monkeypatch.setattr(n.http, "post", post)
    monkeypatch.setattr(n, "_alive", lambda: True)

    class Streamed:
        status_code = 200
        headers = {"content-type": "application/json"}

        async def aiter_raw(self):
            yield b'{"engines": {}}'

        async def aclose(self):
            pass

    async def send(req, stream=True):
        return Streamed()
    monkeypatch.setattr(n.http, "send", send)
    app = create_app(n)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.get("/v1/tts/capabilities", headers={"x-harmony-wait-s": "600"})).status_code == 200
        r = await c.post("/v1/tts/jobs", content=b"{}", headers={"content-type": "application/json",
                                                               "x-harmony-wait-s": "ten"})
    assert r.status_code == 400 and "malformed X-Harmony-Wait-S" in r.text


@pytest.mark.anyio
async def test_a_worker_that_does_not_answer_in_time_is_a_named_504(monkeypatch):
    n = speech_node([{"kind": "drama3_unconditioned", "footprint": {"vram_bytes": 1}}])
    monkeypatch.setattr(n, "_alive", lambda: True)

    async def send(req, stream=True):
        raise httpx.ReadTimeout("slow")
    monkeypatch.setattr(n.http, "send", send)
    app = create_app(n)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/v1/tts/jobs/j/artifacts/audio.wav")
    assert r.status_code == 504 and "proxy_timeout_s" in r.text and not n.holds


@pytest.mark.anyio
async def test_a_worker_that_admits_its_own_work_is_started_not_admitted(monkeypatch):
    """xc-tower 2026-12-04: the perception service routes OCR requests to other nodes; the
    facade admitting its default unit for each request warmed (and, with the snapshot missing,
    failed) a model those requests never use."""
    n = speech_node([{"kind": "ground_locateanything", "footprint": {"vram_bytes": 1}}])
    n.config["worker_admits"] = True
    started = []

    async def post(url, json=None, headers=None, timeout=None):
        raise AssertionError("a worker_admits request must not be admitted by the facade")
    monkeypatch.setattr(n.http, "post", post)
    alive = {"v": False}
    monkeypatch.setattr(n, "_alive", lambda: alive["v"])

    async def start(budgets=None):
        started.append(1)
        alive["v"] = True
    monkeypatch.setattr(n, "_start", start)

    class Streamed:
        status_code = 200
        headers = {"content-type": "application/json"}

        async def aiter_raw(self):
            yield b'{"outcome": "ok"}'

        async def aclose(self):
            pass

    async def send(req, stream=True):
        return Streamed()
    monkeypatch.setattr(n.http, "send", send)
    app = create_app(n)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/v1/perception", content=b'{"requirements": {"model": "zai-org/GLM-OCR"}}',
                         headers={"content-type": "application/json"})
    assert r.status_code == 200 and started == [1] and not n.holds


def test_a_revision_pinned_in_the_worker_env_is_lifted_into_the_unit():
    """xc-tower 2026-12-04: LocateAnything-3B was pinned only as LOCATEANYTHING_REVISION, so the
    catalog, and the fetch that heals a reaped snapshot, did not know which revision it was."""
    from livestack_node.process_node import lift_env_revisions
    sha = "c32291ca5e996f5a7a485845b4f57a233936bba0"
    rows = [{"kind": "ground", "attributes": {"class": "perception", "model": "nvidia/LocateAnything-3B"}},
            {"kind": "drama3", "attributes": {"class": "tts", "model": "fishaudio/drama-3"}},
            {"kind": "pinned", "attributes": {"class": "tts", "model": "a/b", "revision": "keep"}},
            {"kind": "other", "attributes": {"class": "llm", "model": "org/unrelated"}}]
    lift_env_revisions(rows, {"LOCATEANYTHING_REVISION": sha, "POLYTTS_DRAMA3_MODEL_REVISION": "1" * 40,
                              "SOMETHING_REVISION": "not-a-sha"})
    assert rows[0]["attributes"]["revision"] == sha
    assert rows[1]["attributes"]["revision"] == "1" * 40
    assert rows[2]["attributes"]["revision"] == "keep"
    assert "revision" not in rows[3]["attributes"]


@pytest.mark.anyio
async def test_node_admit_wait_s_applies_to_ws_style_begin(monkeypatch):
    """A speech session (`begin` without caller wait_s, as the WS handler calls it)
    on a node configured with `admit_wait_s` must send that budget to the broker
    and record it on the demand log — otherwise cold ASR is refused on pass one
    behind a chat model's serve grace (`wait_budget_s: null`, tower-ubuntu 2026-12-24)."""
    n = node(admit_wait_s=20)
    sent = []
    demands = []

    class Resp:
        def raise_for_status(self): pass
        def json(self): return {"granted": False, "reason": "busy"}

    async def post(url, json=None, headers=None, timeout=None):
        sent.append((json, timeout))
        return Resp()

    monkeypatch.setattr(n.http, "post", post)
    monkeypatch.setattr(n.demand, "record", lambda **kw: demands.append(kw))
    with pytest.raises(Exception):
        await n.begin("flux")
    assert sent, "broker was never asked"
    assert sent[0][0].get("wait_s") == 20
    assert sent[0][1] >= 20
    assert demands and demands[0].get("wait_budget_s") == 20


@pytest.mark.anyio
async def test_caller_wait_s_beats_node_admit_wait_s(monkeypatch):
    n = node(admit_wait_s=20)
    sent = []

    class Resp:
        def raise_for_status(self): pass
        def json(self): return {"granted": False, "reason": "busy"}

    async def post(url, json=None, headers=None, timeout=None):
        sent.append(json)
        return Resp()

    monkeypatch.setattr(n.http, "post", post)
    with pytest.raises(Exception):
        await n.begin("flux", wait_s=3)
    assert sent[0].get("wait_s") == 3
