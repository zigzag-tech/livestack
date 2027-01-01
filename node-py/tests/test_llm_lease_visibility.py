"""Local HTTP lease authority -> real attach capability -> real fleet ranking."""

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import time

import httpx
import pytest
from fastapi import FastAPI

from livestack_node import ManagedUnit, ResidencyPolicy, attach, noop_free
from livestack_node.fleet_rank import rank


@pytest.fixture()
def ledger(monkeypatch):
    cases = {"active": [], "calls": [], "gate": threading.Event()}
    cases["gate"].set()

    class Authority(BaseHTTPRequestHandler):
        def do_GET(self):
            cases["calls"].append(self.path)
            if self.path != "/yakgrid/device-leases":
                self.send_error(404)
                return
            cases["gate"].wait(2)
            body = json.dumps({"device_leases": cases["active"]}).encode()
            self.send_response(cases.get("status", 200))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except BrokenPipeError:
                # The slow-reader control deliberately closes its socket.
                pass

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Authority) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setenv("LIVESTACK_BROKER_URL", base + ",http://127.0.0.1:1")
        monkeypatch.setenv("LIVESTACK_MACHINE_ID", "worker")
        monkeypatch.setenv("LIVESTACK_DEVICE_ID", "worker/card")
        try:
            yield cases
        finally:
            cases["gate"].set()
            server.shutdown()
            thread.join(1)


def application(resident=False, kind="llm"):
    app = FastAPI()
    unit = ManagedUnit("chat", loader=object, freer=noop_free, residency_policy=ResidencyPolicy.UNPINNED)
    manager, _ = attach(app, host_id="worker-llm", kind=kind, units={"chat": unit},
                        idle_seconds=120, coload=True, gpu_call=lambda fn: fn(),
                        readiness=lambda: {"ready": resident, "load": {"in_flight": 3 if resident else 0}})
    if resident:
        manager.ensure("chat")
    return app


async def read(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/livestack/capability")
        assert response.status_code == 200
        return response.json()


def targets(cap):
    node = {**cap, "peer": "http://worker:8188/livestack", "state": "fresh",
            "kinds": ["llm"], "units": [{"kind": "chat", "attributes": {"class": "llm"},
                                       "resident": bool(cap["resident"])}]}
    view = {"generated_at": time.time(), "peers": 1, "hosts": {"worker": {"nodes": [node]}}}
    return rank(view, "llm", require={"class": "llm"})["targets"]


def held(state="exclusive", device="worker/card"):
    return {"state": state, "device_id": device, "owner": "private_holder", "lease_id": "private_id"}


@pytest.mark.parametrize("state", ["draining", "exclusive", "expired_draining"])
def test_exclusive_card_never_wins_even_as_only_cold_option(ledger, state):
    ledger["active"] = [held(state)]
    cap = asyncio.run(read(application()))
    assert not targets(cap)
    assert cap["device_busy"] == "device_reserved"
    assert cap["ready"] is False
    assert cap["load"]["in_flight"] == 0
    assert "private_" not in json.dumps(cap)
    assert ledger["calls"] == ["/yakgrid/device-leases"]


def test_release_clears_the_hold_and_another_card_does_not_block(ledger):
    ledger["active"] = [held()]
    app = application()
    assert not targets(asyncio.run(read(app)))
    ledger["active"] = [held(device="worker/other")]
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        cap = asyncio.run(read(app))
        if "device_busy" not in cap:
            break
        time.sleep(.03)
    assert len(targets(cap)) == 1
    assert cap["device_lease_state"] == "clear"
    assert len(ledger["calls"]) == 2


def test_draining_preserves_residence_and_counts(ledger):
    ledger["active"] = [held("draining")]
    cap = asyncio.run(read(application(True)))
    assert cap["resident"] == ["chat"]
    assert cap["load"]["in_flight"] == 3
    assert cap["load"]["in_flight_source"] == "server"
    assert not targets(cap)


@pytest.mark.parametrize("active", [None, [held("invalid")], [held(), held()],
                                    [held(device="other/card")], [held(device="worker/" + "x" * 140000)]])
def test_unreadable_ledger_is_not_a_free_device(ledger, active):
    ledger["active"] = active
    cap = asyncio.run(read(application()))
    assert cap["device_busy"] == "lease_state_unavailable"
    assert cap["device_lease_state"] == "unavailable"
    assert not targets(cap)


def test_overlapping_slow_observers_share_one_deadline(ledger):
    ledger["gate"].clear()
    app = application()

    async def many():
        return await asyncio.gather(*(read(app) for _ in range(10)))

    start = time.monotonic()
    caps = asyncio.run(many())
    assert time.monotonic() - start < 1.5
    assert ledger["calls"] == ["/yakgrid/device-leases"]
    assert all(c.get("device_busy") == "lease_state_unavailable" for c in caps)


def test_separate_services_and_nonlocal_configuration_do_not_probe(ledger, monkeypatch):
    cap = asyncio.run(read(application(kind="polyasr")))
    assert "device_lease_state" not in cap
    monkeypatch.setenv("LIVESTACK_BROKER_URL", "https://example.invalid")
    cap = asyncio.run(read(application()))
    assert "device_lease_state" not in cap
    assert not ledger["calls"]


def test_split_candidates_need_evidence_for_all_cards(ledger):
    # Directly exercise multi-card identity without relying on the test
    # machine's driver, visible GPU count or configured hardware.
    from livestack_node.llm_device_lease import local_lease_probe

    def available():
        observe = local_lease_probe("llm", ["worker/card", "worker/b"])
        out = {"ready": True}
        observe.project(out)
        return out

    ledger["active"] = [held()]
    assert available() == {"ready": True, "device_lease_state": "clear"}
    ledger["active"].append(held("expired_draining", "worker/b"))
    assert available()["device_busy"] == "device_reserved"


def test_unavailable_authority_is_not_replaced_by_a_fleet_request(ledger):
    ledger["status"] = 404
    app = application()
    cap = asyncio.run(read(app))
    assert not targets(cap)
    assert cap["device_busy"] == "lease_state_unavailable"
    assert ledger["calls"] == ["/yakgrid/device-leases"]
