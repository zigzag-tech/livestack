"""Exercise the host's actual atomic drain records through both serving paths."""
import asyncio
import json
from pathlib import Path
import time

import httpx
import pytest

from livestack_node import drains
import fleet_route
from test_yakgrid_llm_regional_routing import _Target, _client, _node, _view, node, srv  # noqa: F401
from test_yakgrid_reader_disconnect import _listener, _until
from unit_queue import Queues


@pytest.mark.parametrize("scope", ["node", "broker"])
@pytest.mark.parametrize("routed", [True, False])
def test_drain_fences_new_resident_calls_preserving_old_tickets(scope, routed, srv, node, tmp_path, monkeypatch):
    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    ledger = drains.DrainStore()
    target = srv.SELF_BASE + "/livestack"
    name = "llm_title"
    reply = {"choices": [{"message": {"content": "still running"}}]}
    engine = _Target([("200", reply), ("200", reply)])
    monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: {name}))
    monkeypatch.setattr(srv, "_vllm_up", lambda timeout=2.0, name="": True)
    monkeypatch.setattr(srv, "_base_of", lambda unit: engine.base)
    monkeypatch.setattr(srv, "_max_concurrent", lambda unit: 1)
    queues = Queues()
    monkeypatch.setattr(srv, "_QUEUES", queues)

    async def exercise():
        async with _listener(srv.app) as base, httpx.AsyncClient(timeout=8) as client:
            def call(rid, budget=5):
                headers = {"x-request-id": rid}
                if routed:
                    headers["x-yakgrid-routed"] = "test;expect=warm;v=1"
                return client.post(base + "/v1/chat/completions", headers=headers,
                                   json={"model": "require:class=llm", "yakgrid_max_wait_s": budget,
                                         "messages": [{"role": "user", "content": "hello"}]})

            held = queues.acquire(name, 1, service_s=1)
            existing = asyncio.create_task(call("queued"))
            try:
                await _until(lambda: queues.status(name, 1)["waiting"] == 1, "first request never queued")
                if scope == "node":
                    drain = ledger.start("node", target + "/", [name], "safe restart", 90, None)
                else:           # the broker's restart stops this facade too (restarts.py)
                    drain = ledger.start("broker", None, [], "safe restart", 90, None, ports=[srv.NODE_PORT])
                refused = await call("fenced", 0)
                assert refused.status_code == 429
                detail = refused.json()["detail"]
                assert detail["error"] == "draining" and detail["drain_id"] == drain["drain_id"]
                assert "safe restart" in detail["reason"]
                assert refused.headers["retry-after"] == str(detail["retry_after_s"]) == "5"
                row, = node["demand"]
                assert row["unit"] == name and row["request_id"] == "fenced"
                assert row["drain_id"] == drain["drain_id"] and row["outcome"] == "refused"
                assert row["http_status"] == 429 and row["queue_ms"] is None
                assert not existing.done() and not engine.got and node["ensure"] == 0
                assert queues.status(name, 1)["waiting"] == 1
            finally:
                held.release()
                first = await existing
            assert first.status_code == 200 and first.json() == reply
            ledger.update(drain["drain_id"], state="cancelled")
            assert (await call("reopened")).status_code == 200
            assert [row["rid"] for row in engine.got] == ["queued", "reopened"]
            assert node["admit"] == 0 and node["ensure"] == 2
    asyncio.run(exercise())


def _classification():
    return {"model": "require:class=llm", "state": {"turn": "The build is ready."},
            "questions": {"next": {"type": "choice", "instructions": "Choose a check",
                                   "criteria": {"a": "inspect build", "b": "inspect logs"}}}}


def test_classifier_reports_only_single_question_pre_admission_drain(srv, node, tmp_path, monkeypatch):
    """Use the actual classifier -> chat HTTP hop, ledger and admission check."""
    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    ledger = drains.DrainStore()
    name = "llm_title"
    monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: {name}))
    monkeypatch.setattr(srv, "_vllm_up", lambda timeout=2.0, name="": True)
    monkeypatch.setattr(srv, "_SHARED_CLIENT", None)
    drain = ledger.start("unit", name, [name], "private operator note", 90, None)

    async def exercise():
        async with _listener(srv.app) as base, httpx.AsyncClient(timeout=8) as client:
            monkeypatch.setattr(srv, "NODE_PORT", int(base.rsplit(":", 1)[1]))
            try:
                body = _classification()
                for batch in (False, True):
                    if batch:
                        body["questions"]["more"] = body["questions"]["next"]
                    response = await client.post(base + "/v1/classifier", json=body)
                    assert response.status_code == 429 and response.headers["retry-after"] == "5"
                    row = node["demand"][-1]
                    assert row["drain_id"] == drain["drain_id"] and row["queue_ms"] is None
                    assert node["admit"] == node["ensure"] == 0
                    expected = "upstream rate limit" if batch else {"error": "draining", "retry_after_s": 5}
                    assert response.json() == {"detail": expected}
            finally:
                if srv._SHARED_CLIENT is not None:
                    await srv._SHARED_CLIENT.aclose()

    asyncio.run(exercise())


def test_classifier_rejects_ambiguous_drain_evidence(srv, node, monkeypatch):
    # The real ledger cannot emit these broken or contradictory wire responses.
    detail = {"error": "draining", "drain_id": "a123456789ab", "reason": "private", "retry_after_s": 5}
    body = json.dumps({"detail": detail})
    replies = [
        (json.dumps({"detail": {**detail, "drain_id": "unknown"}}), "5"),
        (json.dumps({"detail": {**detail, "retry_after_s": 5.0}}), "5"),
        (json.dumps({"detail": {**detail, "reason": ""}}), "5"),
        (json.dumps({"detail": {**detail, "other": "quota"}}), "5"),
        (json.dumps({"detail": detail, "error": "quota"}), "5"),
        (body.replace('"error":', '"error": "quota", "error":'), "5"),
        (body, "6"), (body, None),
    ]
    class LocalChat:
        async def post(self, url, **kwargs):
            headers = {"Retry-After": retry} if retry else {}
            return httpx.Response(429, text=raw, headers=headers)

    async def shared():
        return LocalChat()

    monkeypatch.setattr(srv, "_shared_client", shared)
    with _client(srv) as client:
        for raw, retry in replies:
            response = client.post("/v1/classifier", json=_classification())
            assert response.status_code == 429
            assert response.json() == {"detail": "upstream rate limit"}


def test_scope_deadline_and_rename_preserve_authority(tmp_path, monkeypatch):
    # Controlling the clock tests expiry on an unchanged inode deterministically.
    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    now = time.time()
    store = drains.DrainStore(clock=lambda: now)
    here, elsewhere = "http://this:8188/livestack", "http://peer:8188/livestack"
    check = lambda: drains.serving_fence(here, "llm_title")
    assert check() is None
    store.start("broker", None, [], "host service", 120, None)
    store.start("node", elsewhere, ["llm_title"], "different node", 120, None)
    store.start("unit", "other", ["other"], "different unit", 120, None)
    assert check() is None
    record = store.start("unit", "llm_title", ["llm_title"], "this kind", 120, None)
    drain_id = record["drain_id"]
    assert check()["drain_id"] == drain_id
    store.update(drain_id, state="drained")
    assert check()["drain_id"] == drain_id
    monkeypatch.setattr(drains.time, "time", lambda: now + 121)
    assert check() is None
    for state in ("acting", "verifying"):
        store.update(drain_id, state=state)
        assert check()["drain_id"] == drain_id
    store.update(drain_id, state="done")
    assert check() is None
    # A new resident unit on the same node cannot defeat a whole-node drain.
    node_drain = store.start("node", here, ["other"], "node", 300, None)
    assert check()["drain_id"] == node_drain["drain_id"]


@pytest.mark.parametrize("bad", [b"{", b"{}", b'[{"state":"fencing"}]', b'[{"state":"unrecognized"}]',
                                  b"[" + b" " * (1 << 20) + b"]"])
def test_bad_snapshot_defers_without_calling_the_engine(bad, srv, node, tmp_path, monkeypatch):
    # Invalid evidence has a different HTTP and demand outcome from queue pressure.
    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    path = Path(drains.default_path())
    path.write_bytes(bad)
    monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: {"llm_title"}))
    monkeypatch.setattr(srv, "_vllm_up", lambda timeout=2.0, name="": True)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=srv.app),
                                     base_url="http://node") as client:
            response = await client.post("/v1/chat/completions",
                                         headers={"x-yakgrid-routed": "test;expect=warm;v=1"},
                                         json={"model": "require:class=llm",
                                               "messages": [{"role": "user", "content": "hello"}]})
        assert response.status_code == 503
        assert response.json()["detail"]["error"] == "drain_snapshot_unavailable"
        assert node["ensure"] == node["admit"] == 0
        row, = node["demand"]
        assert row["drain_error"] == "drain_snapshot_unavailable" and row["unit"] == "llm_title"
        path.write_text(json.dumps([]))
        assert drains.serving_fence(srv.SELF_BASE + "/livestack", "llm_title") is None
    asyncio.run(exercise())


def test_only_a_ready_copy_on_another_host_counts_as_warm_elsewhere():
    here, there = _node("this", "na", True), _node("other", "cn", True)
    also_here = _node("this", "na", True, peer_port=8198)
    seen = lambda *nodes: fleet_route.warm_elsewhere(_view(*nodes), "http://this:8188")
    assert seen(here, there) == {"llm_a"}
    assert seen(here, also_here) == set()
    assert seen(here, {**there, "ready": False}) == set()
    assert seen(here, _node("other", "cn", False)) == set()
    there["units"][0]["fenced"] = True              # it is making room too
    assert seen(here, there) == set()
    assert fleet_route.warm_elsewhere(None, "http://this:8188") == set()


@pytest.mark.parametrize("routed", [True, False])
def test_a_unit_stepping_aside_hands_its_callers_to_the_warm_copy(routed, srv, node, tmp_path, monkeypatch):
    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    name = "llm_title"
    reply = {"choices": [{"message": {"content": "from the other host"}}]}
    here, other = _Target([]), _Target([("200", reply)])
    monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: {name}))
    monkeypatch.setattr(srv, "_vllm_up", lambda timeout=2.0, name="": True)
    monkeypatch.setattr(srv, "_base_of", lambda unit: here.base)
    unit = {"kind": name, "resident": True, "attributes": {"class": "llm", "params_b": 27}}
    row = lambda peer: {"peer": peer + "/livestack", "state": "fresh", "ready": True,
                        "kinds": ["llm"], "region": "na", "detail": "resident", "units": [unit]}
    monkeypatch.setattr(srv, "FLEET_URL", "http://fleet.invalid:8801")
    monkeypatch.setattr(srv, "_fleet_view", lambda url: {"generated_at": time.time(), "hosts": {
        "here": {"nodes": [row(srv.SELF_BASE)]}, "other": {"nodes": [row(other.base)]}}})
    monkeypatch.setattr(srv.DEMAND, "status", dict, raising=False)
    assert srv._UNITS[name].extra_report()["can_yield"] is False
    monkeypatch.setattr(srv, "_WARM_ELSEWHERE",
                        fleet_route.warm_elsewhere(srv._fleet_view(""), srv.SELF_BASE))
    assert srv._UNITS[name].extra_report()["can_yield"] is True

    drains.Yields(drains.DrainStore(), "flux-1", None).sync({name: "flux"})
    assert srv._UNITS[name].extra_report()["fenced"] is True
    with _client(srv) as c:
        r = c.post("/v1/chat/completions",
                   headers={"x-yakgrid-routed": "lappy;expect=warm;v=1"} if routed else {},
                   json={"model": "require:class=llm", "messages": [{"role": "user", "content": "x"}]})
    if routed:          # the router that sent it picks the copy that is staying
        assert r.status_code == 409
        assert (r.json()["error"], r.json()["reason"]) == ("route_stale", "stepping_aside")
    else:
        assert r.status_code == 200 and r.json() == reply
    assert len(other.got) == (0 if routed else 1)
    assert not here.got and node["ensure"] == node["admit"] == 0
