"""A request the engine cannot tokenize without crashing is refused before it
reaches the engine, and costs no queue place. zz-whitby 2026-12-02: a ~50 KB run
with no whitespace segfaulted llama-server (inkling_mini) and 502'd every request
in flight on it, including another caller's long writer call."""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1] / "examples" / "harmony-llm" / "server.py"


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    import os
    root = tmp_path_factory.mktemp("runs")
    units = root / "units.json"
    units.write_text(json.dumps([
        {"name": "inkling_mini", "model": "m/inkling", "port": 8192, "footprint_gb": 22,
         "engine": "llamacpp", "llamacpp_bin": "/opt/llama-server", "gguf": "/m/x.gguf",
         "max_model_len": "131072", "default": True,
         "attributes": {"class": "llm", "family": "inkling", "params_b": 26.4}},
    ]))
    os.environ.update({"HARMONY_LLM_UNITS_FILE": str(units),
                       "HARMONY_UNIT_COSTS_FILE": str(root / "unit-costs.jsonl"),
                       "HARMONY_LLM_WARM_ON_START": "0"})
    spec = importlib.util.spec_from_file_location("harmony_llm_server_runs", HERE)
    module = importlib.util.module_from_spec(spec)
    sys.modules["harmony_llm_server_runs"] = module
    try:
        spec.loader.exec_module(module)
    except Exception as e:
        pytest.skip(f"harmony-llm server not importable here: {e}")
    return module


def test_a_long_unbroken_run_is_a_400_and_never_queued(srv, monkeypatch):
    from fastapi.testclient import TestClient
    from engines.llamacpp import max_unbroken_chars
    queued = []

    async def queue_admit(*a, **k):
        queued.append(1)
        raise AssertionError("queued a request the engine cannot take")

    monkeypatch.setattr(srv, "_queue_admit", queue_admit)
    monkeypatch.setattr(srv, "admit", lambda *a, **k: {
        "granted": True, "kind": "inkling_mini", "device_id": srv.DEVICE_ID_SELF})
    monkeypatch.setattr(srv, "_held_elsewhere", lambda name: None)
    monkeypatch.setattr(srv, "_foreign_listener", lambda name: False)
    monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: {"inkling_mini"}))
    limit = max_unbroken_chars(srv.SPECS["inkling_mini"])
    with TestClient(srv.app) as client:
        r = client.post("/v1/chat/completions", json={
            "model": "inkling_mini", "max_tokens": 1,
            "messages": [{"role": "user", "content": "x" * (limit + 1)}]})
    assert r.status_code == 400, r.text
    assert "unbroken run" in r.text and str(limit) in r.text
    assert queued == []


def test_a_schema_property_named_type_is_walked_not_crashed_on(srv):
    # zz-whitby 2026-12-24: a json_schema whose `properties` has a field called
    # "type" makes `v.get("type")` a dict, and the media-part lookup raised
    # `TypeError: unhashable type: 'dict'` -- a 500 on every retry.
    from engines.llamacpp import _longest_run
    body = {"response_format": {"type": "json_schema", "json_schema": {"schema": {
        "type": "object", "properties": {
            "type": {"type": "string", "description": "y" * 40}}}}}}
    assert _longest_run(body, 1000) == 40
    assert _longest_run({"type": ["string", "null"], "description": "z" * 30}, 1000) == 30


def test_a_class_the_request_contradicts_is_refused_not_overwritten(srv, monkeypatch):
    # zz-whitby 2026-12-02: `require:class=nosuchthing` on /chat/completions was
    # answered 200 -- the path-derived class=llm overwrote the caller's clause.
    from fastapi.testclient import TestClient
    called = []
    monkeypatch.setattr(srv, "admit", lambda *a, **k: called.append(1) or {"granted": False})
    with TestClient(srv.app) as client:
        r = client.post("/v1/chat/completions", json={
            "model": "require:class=nosuchthing", "max_tokens": 1,
            "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 503, r.text
    assert "nothing satisfies" in r.text and "nosuchthing" in r.text
    assert called == []


def test_a_matching_class_is_still_served_as_asked():
    import importlib
    srv = sys.modules["harmony_llm_server_runs"]
    assert srv._and_derived({"class": "llm", "family!=": "x"}, {"class": "llm"}) == \
        {"class": "llm", "family!=": "x"}


def _require_vision(client):
    return client.post("/v1/chat/completions", json={
        # These checks cover the terminal response, including a permanent
        # degrade. Do not wait out the 300-second admission lease per case.
        "model": "require:class=llm", "max_tokens": 1, "harmony_max_wait_s": 0,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "what is this"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}]})


def test_a_degraded_admit_names_its_reason_instead_of_nothing_satisfies(srv, monkeypatch):
    # xc-tower-ubuntu 2026-12-02: while flash_next cold-loaded, an image request
    # got `503 nothing satisfies {'class': 'llm', 'vision': True}` with no reason
    # and no log line. The broker had answered the degrade shape (granted, no
    # kind); the node read "no kind" as "nothing satisfies".
    from fastapi.testclient import TestClient
    monkeypatch.setattr(srv, "_local_satisfies", lambda n, r: True)
    monkeypatch.setattr(srv, "_held_on_host", lambda name: None)
    monkeypatch.setattr(srv, "_procs", {})
    monkeypatch.setattr(srv, "admit", lambda *a, **k: {
        "granted": True, "device_id": None, "degraded": "TimeoutError: timed out"})
    with TestClient(srv.app) as client:
        r = _require_vision(client)
    assert r.status_code == 503, r.text
    assert "arbitration unavailable" in r.text and "TimeoutError: timed out" in r.text
    assert "nothing satisfies" not in r.text


def test_a_degraded_admit_waits_on_a_satisfying_unit_this_node_already_started(srv, monkeypatch):
    from fastapi.testclient import TestClient

    async def queue_admit(name, body, ctx, request):
        assert callable(request.is_disconnected)
        raise _Served(name)

    class _Served(Exception):
        pass

    monkeypatch.setattr(srv, "_local_satisfies", lambda n, r: True)
    monkeypatch.setattr(srv, "_held_on_host", lambda name: None)
    monkeypatch.setattr(srv, "_foreign_listener", lambda name: False)
    monkeypatch.setattr(srv, "_procs", {"inkling_mini": object()})
    monkeypatch.setattr(srv, "_queue_admit", queue_admit)
    monkeypatch.setattr(srv, "admit", lambda *a, **k: {
        "granted": True, "device_id": None, "degraded": "TimeoutError: timed out"})
    with TestClient(srv.app, raise_server_exceptions=True) as client:
        with pytest.raises(_Served, match="inkling_mini"):
            _require_vision(client)


def test_a_refusal_always_carries_a_reason(srv, monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setattr(srv, "_local_satisfies", lambda n, r: True)
    monkeypatch.setattr(srv, "_held_on_host", lambda name: None)
    monkeypatch.setattr(srv, "_procs", {})
    monkeypatch.setattr(srv, "admit", lambda *a, **k: {"granted": False})
    with TestClient(srv.app) as client:
        r = _require_vision(client)
    assert r.status_code == 503, r.text
    assert "nothing satisfies" in r.text and "the broker refused without a reason" in r.text
