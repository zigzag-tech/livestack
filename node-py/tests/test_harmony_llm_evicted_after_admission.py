"""A request admitted while its unit was resident must not reload it after an eviction.

zz-whitby 2026-12-19 20:58: a chat request took the resident shortcut (no admission)
while qwen4_35b was busy, then waited in the unit's queue. A lease drain evicted the
model, and when the request reached its slot `manager.ensure` started the engine again
without asking the broker, onto the card the exclusive leaseholder had just been given.
"""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1] / "examples" / "harmony-llm" / "server.py"


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    import os
    units = tmp_path_factory.mktemp("units") / "units.json"
    units.write_text(json.dumps([
        {"name": "llm_general", "model": "m/8b", "port": 8189, "footprint_gb": 8,
         "attributes": {"class": "llm", "params_b": 8}},
    ]))
    os.environ["HARMONY_LLM_UNITS_FILE"] = str(units)
    spec = importlib.util.spec_from_file_location("harmony_llm_server_evicted", HERE)
    module = importlib.util.module_from_spec(spec)
    sys.modules["harmony_llm_server_evicted"] = module
    try:
        spec.loader.exec_module(module)
    except Exception as e:                      # vLLM/torch absent in CI
        pytest.skip(f"harmony-llm server not importable here: {e}")
    return module


@pytest.fixture
def loads(srv, monkeypatch):
    started = []
    monkeypatch.setattr(srv, "_load", lambda name="", device=None, budget=None: started.append(name) or object())
    monkeypatch.setattr(srv, "_free", lambda name="": None)
    yield started
    if "llm_general" in srv.manager.resident:
        srv._gpu_call(lambda: srv.manager.request_evict("llm_general"))


def test_an_eviction_after_admission_refuses_the_reload(srv, loads):
    srv._ensure_on_gpu("llm_general")                       # resident, as when the request arrived
    seen = dict(srv.manager.evictions)
    srv._gpu_call(lambda: srv.manager.request_evict("llm_general"))   # the lease drain
    assert srv.manager.evictions["llm_general"] == seen.get("llm_general", 0) + 1
    with pytest.raises(srv._NoRoom):
        srv._ensure_on_gpu("llm_general", seen)
    assert loads == ["llm_general"]                         # the first load only
    assert "llm_general" not in srv.manager.resident


def test_no_eviction_since_admission_still_loads(srv, loads):
    seen = dict(srv.manager.evictions)
    srv._ensure_on_gpu("llm_general", seen)
    assert loads == ["llm_general"]
    assert "llm_general" in srv.manager.resident
