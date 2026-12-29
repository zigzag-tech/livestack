"""Read-only unit advice uses owner evidence, independent of admission."""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from livestack_node import fleet_mcp as m

GIB = 1024 ** 3
PROPOSAL = {"kind": "proposed", "host": "worker", "footprint": {"vram_gb": 8},
            "attributes": {"class": "llm"}}


def fleet(owner="worker"):
    def node(card):
        return {"peer": f"http://invalid.invalid/{card}", "state": "fresh", "device_id": f"worker/{card}",
                "device_mem": {"capacity": 24 * GIB, "free": 12 * GIB},
                "units": [{"kind": "resident", "attributes": {"class": "llm"}, "busy": False,
                           "priority": 120, "residency": 2, "footprint": {"vram_bytes": 10 * GIB}, "resident": True}]}

    return {"hosts": {"worker": {"nodes": [node("a"), node("b")]}}, "vantage_host": owner, "dispatch": True,
            "device_leases": []}


def lease(state="exclusive"):
    return {"device_id": "worker/a", "state": state, "lease_id": "private-handle", "owner": "private-owner"}


@pytest.mark.parametrize("state", ["exclusive", "draining", "expired_draining"])
def test_plan_blocks_active_card_only_even_when_physical_memory_fits(state):
    view = fleet()
    view["device_leases"] = [lease(state)]
    result = m.plan_unit(view, PROPOSAL)
    assert [r["verdict"] for r in result["fit"]] == ["blocked_by_lease", "fits_now"]
    assert result["ok"] and "private-" not in json.dumps(result)
    target = dict(PROPOSAL, device_id="worker/a", footprint={"vram_gb": 16})
    blocked = m.plan_unit(view, target)
    assert not blocked["ok"] and blocked["fit"][0]["verdict"] == "blocked_by_lease"
    assert not any("evict" in warning for warning in blocked["warnings"])
    assert not m.plan_unit(view, dict(target, attributes={"class": "llm", "backend": "cpu"}))["ok"]
    view["device_leases"].clear()
    assert m.plan_unit(view, target)["fit"][0]["verdict"] == "fits_after_eviction"


def test_gpu_plan_cannot_use_host_ram_while_the_only_gpu_is_leased():
    view = fleet()
    cpu = view["hosts"]["worker"]["nodes"][1]
    cpu.update(device_id="worker/cpu", device_mem={"capacity": 128 * GIB, "free": 100 * GIB},
               units=[{"kind": "embed", "attributes": {"class": "embed", "backend": "cpu"}}])
    view["device_leases"] = [lease()]
    result = m.plan_unit(view, PROPOSAL)
    assert not result["ok"]
    assert [r["verdict"] for r in result["fit"]] == ["blocked_by_lease", "never_fits"]
    target = dict(PROPOSAL, device_id="worker/cpu")
    assert not m.plan_unit(view, target)["ok"]
    cpu_plan = dict(target, attributes={"class": "embed", "backend": "cpu"}, footprint={"ram_gb": 1})
    assert m.plan_unit(view, cpu_plan)["fit"][0]["verdict"] == "fits_now"
    view["device_leases"].clear()
    assert m.plan_unit(view, PROPOSAL)["ok"]


@pytest.fixture
def owner():
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    replies = {"status": 200, "data": {"device_leases": [lease()]}, "requests": []}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            replies["requests"].append(self.path)
            self.send_response(replies["status"])
            if replies["status"] == 302:
                self.send_header("Location", "/redirect")
            self.end_headers()
            self.wfile.write(json.dumps(replies["data"]).encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.03})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", replies
        finally:
            server.shutdown()
            thread.join(timeout=2)


def call(mid, proposal):
    return {"jsonrpc": "2.0", "id": mid, "method": "tools/call",
            "params": {"name": "harmony_plan_unit", "arguments": proposal}}


def test_regional_plans_share_a_targeted_authority_read_within_one_batch(owner):
    url, replies = owner
    view = fleet("relay")
    view["dispatch"] = False
    # A merged node locator is never a broker destination. The observer
    # itself also reports an empty local set while the worker is held.
    app = FastAPI()
    m.mount(app, lambda: view, lease_peers=lambda: [f"worker={url}", "http://invalid.invalid"])
    target = {**PROPOSAL, "device_id": "worker/a", "plan_lease_states": {"worker": {}}}
    with TestClient(app) as client:
        def plan():
            return client.post("/fleet/units/plan", json=target).json()

        results = client.post("/mcp", json=[call(1, target), call(2, PROPOSAL)]).json()
        one, both = [json.loads(r["result"]["content"][0]["text"]) for r in results]
        assert not one["ok"] and one["fit"][0]["verdict"] == "blocked_by_lease"
        assert both["ok"] and both["fit"][1]["verdict"] == "fits_now"
        assert "private-" not in json.dumps(results)
        assert replies["requests"] == ["/harmony/device-leases"]
        assert plan() == one
        replies["data"] = {"device_leases": []}
        assert plan()["fit"][0]["verdict"] == "fits_now"
        assert replies["requests"] == ["/harmony/device-leases"] * 3
        for data in ({}, {"device_leases": [{}]}, {"device_leases": [lease("bad")]},
                     {"device_leases": [lease(), lease()]}, {"device_leases": [], "padding": "x" * (129 * 1024)}):
            replies["data"] = data
            answer = plan()
            assert not answer["ok"] and answer["fit"][0]["verdict"] == "unknown"
        replies["status"] = 302
        assert plan()["fit"][0]["verdict"] == "unknown"
        assert "/redirect" not in replies["requests"]


def test_untrusted_node_address_cannot_replace_a_missing_operator_link(owner):
    url, replies = owner
    view = fleet("relay")
    view["hosts"]["worker"]["nodes"][0]["peer"] = url
    app = FastAPI()
    m.mount(app, lambda: view, lease_peers=lambda: [url, f"other={url}"])
    with TestClient(app) as client:
        result = client.post("/fleet/units/plan", json={**PROPOSAL, "url": url}).json()
        assert not result["ok"] and all(r["verdict"] == "unknown" for r in result["fit"])
        assert not replies["requests"]


def test_local_broker_uses_real_active_set_during_release_and_expiry(tmp_path):
    from livestack_node.device_leases import DeviceLeaseStore

    store = DeviceLeaseStore(str(tmp_path / "leases.sqlite"))
    try:
        def check():
            view = {**fleet(), "device_leases": store.active()}
            return m.plan_unit(view, PROPOSAL)["fit"][0]

        assert check()["verdict"] == "fits_now"
        row = store.begin("one", "worker/a", "private-owner", min_free_bytes=1024, wait_timeout_s=10, ttl_s=30, now=100)
        assert check()["why"].endswith("draining")
        store.mark_exclusive("one", row["lease_id"], 4096, 105)
        assert check()["why"].endswith("exclusive")
        store.expire(137)
        assert check()["why"].endswith("expired_draining")
        assert store.release(row["lease_id"], 138)
        assert check()["verdict"] == "fits_now"
    finally:
        store.close()


def test_batch_contact_bound_and_observer_cannot_clear_a_device(owner, monkeypatch):
    import asyncio

    from livestack_node import fleet_fit_leases

    url, replies = owner
    names = [f"h{i}" for i in range(12)]
    peers = [f"{h}={url}" for h in names]
    replies["data"] = {"device_leases": []}
    view = asyncio.run(fleet_fit_leases.with_owner_reads({}, names, lambda: peers))
    assert len(replies["requests"]) == fleet_fit_leases.MAX_HOSTS
    assert fleet_fit_leases.for_host(view, names[0]) == {}
    assert fleet_fit_leases.for_host(view, names[-1]) is None
    assert not m.plan_unit({**fleet(), "dispatch": False}, PROPOSAL)["ok"]

    def delayed(host, base):
        import time
        time.sleep(0.08)
        return {}

    monkeypatch.setattr(fleet_fit_leases, "_read", delayed)
    monkeypatch.setattr(fleet_fit_leases, "TIMEOUT_S", 0.01)
    view = asyncio.run(fleet_fit_leases.with_owner_reads({}, [names[0]], lambda: peers))
    assert fleet_fit_leases.for_host(view, names[0]) is None
