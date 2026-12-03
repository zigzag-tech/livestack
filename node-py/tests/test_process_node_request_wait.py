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
