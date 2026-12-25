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


# Use actual engine queue slots. A consumer lease or manager flag would hide
# the missing connection between the queue, /residence and delayed evictions.
def test_last_inflight_slot_protects_residence_and_rejects_stale_plan(srv, loads, monkeypatch):
    import asyncio
    import httpx
    name = "llm_general"
    monkeypatch.setattr(srv, "_QUEUES", srv._Queues())
    monkeypatch.setattr(srv, "_max_concurrent", lambda n: 2)
    srv._ensure_on_gpu(name)
    old = dict(srv.manager.evictions)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=srv.app),
                                     base_url="http://test") as client:
            async def sample():
                data = (await client.get("/livestack/residence")).raise_for_status().json()
                unit, = [row for row in data["units"] if row["kind"] == name]
                return unit["resident"], unit["busy"], unit["queue"]["in_flight"]

            async def evict():
                return await client.post("/livestack/model/evict", json={"unit": name})

            # The broker could legitimately have planned a switch at this point.
            assert await sample() == (True, False, 0)
            first = srv._QUEUES.acquire(name, 2)
            second = srv._QUEUES.acquire(name, 2)
            try:
                two = await sample()
                first.release()
                one = await sample()
                stale = await evict()
                assert (two, one, stale.status_code) == ((True, True, 2), (True, True, 1), 409)
                assert "in-flight" in stale.text
                assert srv.manager.evictions == old
                assert name in srv.manager.resident
            finally:
                first.release()
                second.release()
            assert await sample() == (True, False, 0)
            assert (await evict()).status_code == 200
            assert await sample() == (False, False, 0)
            assert loads == [name]

    asyncio.run(exercise())


def test_idle_sweep_never_evicts_active_request_after_usage_expires(srv, loads, monkeypatch):
    name = "llm_general"
    monkeypatch.setattr(srv, "_QUEUES", srv._Queues())
    srv._ensure_on_gpu(name)
    slot = srv._QUEUES.acquire(name, srv._max_concurrent(name))
    try:
        srv._gpu_call(lambda: srv.manager.coordinator._drop_usage(name))
        srv._gpu_call(srv.manager.maybe_evict)
        assert name in srv.manager.resident
    finally:
        slot.release()
    srv._gpu_call(srv.manager.maybe_evict)
    assert name not in srv.manager.resident


def test_waiting_demand_is_not_service_and_old_nodes_report_activity_per_card():
    from livestack_node.hostbroker import RestPeer

    # Mixed-version /residence rows have only the non-usage lease bit. The
    # in-flight count must still protect all cards, and waiting alone must not.
    peer = RestPeer("http://127.0.0.1:1/livestack")
    for devices in [[], ["h/g0", "h/g1"]]:
        for lease, running, waiting in [(False, 2, 3), (False, 0, 4), (True, 0, 0), (False, 0, 0)]:
            peer._snap = {"device_id": "h/g0", "units": [{
                "kind": "llm_general", "devices": devices, "busy": lease, "resident": True,
                "queue": {"in_flight": running, "waiting": waiting},
            }]}
            placements = peer.placements()
            assert [p.device_id for p in placements] == (devices or ["h/g0"])
            assert all(p.busy == (lease or running > 0) for p in placements)
            assert all(p.queued == running + waiting for p in placements)
