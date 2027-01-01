"""Exclusive-device admission through the real hostd ASGI application."""
import asyncio

import pytest

pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from livestack_node.hostbroker import HostBroker  # noqa: E402
from livestack_node.hostd import build_app  # noqa: E402
from livestack_node.planner import Device, Placement, Residency, Unit  # noqa: E402


class _Peer:
    def __init__(self, base, kind, *, resident=True):
        self.base = base
        self.host_id = "node_d"
        self.device_id = "gpu0"
        self.unit = Unit(kind, {"vram_bytes": 4_000}, priority=20,
                         residency=Residency.UNPINNED, min_residency_s=0)
        self._resident = resident
        self.siblings = ()      # other tenants of the same card
        self.calls = []

    def units(self):
        return {self.unit.kind: self.unit}

    def placements(self):
        return ([Placement(self.unit.kind, self.device_id, loaded_at=0.0)]
                if self._resident else [])

    def device_memory(self):
        # A resident tenant holds its footprint; an exclusive drain only evicts
        # what the lease still needs, so the card must not read as empty.
        held = sum(4_000 for peer in (self, *self.siblings) if peer._resident)
        return {"vram_bytes": 24_000 - held}

    def device_capacity(self):
        return {"vram_bytes": 24_000}

    def warm(self, kind, device=None, budget=None):
        self.calls.append(("warm", kind))
        self._resident = True

    def evict(self, kind):
        self.calls.append(("evict", kind))
        self._resident = False

    def reclaim(self):
        self.calls.append(("reclaim",))
        return {"freed_bytes": 0}


def _broker(peers, clock):
    device = Device("gpu0", "node_d", capacity={"vram_bytes": 24_000},
                    reserved={"vram_bytes": 0})
    return HostBroker([device], peers, clock=clock)


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                             base_url="http://testserver")


def _exclusive_body(request_id="http-exclusive", owner="alice"):
    return {
        "id": request_id,
        "kind": "alpha",
        "owner": owner,
        "exclusive_device": True,
        "selector": {"device_id": "gpu0"},
        "min_free_bytes": 24_000,
        "wait_timeout_s": 5,
        "ttl_seconds": 30,
    }


def test_http_exclusive_lifecycle_drains_fences_heartbeats_and_releases(
        tmp_path, monkeypatch):
    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    now = [1000.0]
    alpha = _Peer("http://alpha", "alpha")
    beta = _Peer("http://beta", "beta")
    alpha.siblings, beta.siblings = (beta,), (alpha,)
    broker = _broker([alpha, beta], lambda: now[0])
    app = build_app(broker)

    async def exercise():
        async with _client(app) as client:
            acquired = await client.post("/admit", json=_exclusive_body())
            lease_id = acquired.json()["lease_id"]

            ordinary = await client.post("/admit", json={
                "id": "ordinary-other", "kind": "alpha", "owner": "bob"})
            wrong_owner = await client.post("/admit", json={
                "id": "wrong-owner", "kind": "alpha", "owner": "bob",
                "device_lease_id": lease_id,
                "selector": {"device_id": "gpu0"}})
            wrong_device = await client.post("/admit", json={
                "id": "wrong-device", "kind": "alpha", "owner": "alice",
                "device_lease_id": lease_id,
                "selector": {"device_id": "gpu1"}})
            owner = await client.post("/admit", json={
                "id": "owner-work", "kind": "alpha", "owner": "alice",
                "device_lease_id": lease_id})
            now[0] = 1010.0
            heartbeat = await client.post(
                f"/lease/{lease_id}/heartbeat", json={"ttl_seconds": 45})
            renewed_expiry = broker.exclusive_store.get_lease(lease_id)["expires_at"]
            now[0] = 1020.0
            released = await client.post(f"/lease/{lease_id}/release")
            repeated_release = await client.post(f"/lease/{lease_id}/release")
            after_release_heartbeat = await client.post(
                f"/lease/{lease_id}/heartbeat")
            shared = await client.post("/admit", json={
                "id": "shared-after", "kind": "beta", "owner": "bob"})
            return {
                "acquired": acquired.json(), "ordinary": ordinary.json(),
                "wrong_owner": wrong_owner.json(),
                "wrong_device": wrong_device.json(), "owner": owner.json(),
                "heartbeat": heartbeat.json(), "renewed_expiry": renewed_expiry,
                "released": released.json(),
                "repeated_release": repeated_release.json(),
                "after_release_heartbeat": after_release_heartbeat.json(),
                "shared": shared.json(), "lease_id": lease_id,
            }

    result = asyncio.run(exercise())
    acquired = result["acquired"]
    assert acquired["granted"] is True
    assert acquired["state"] == "exclusive"
    assert acquired["device_id"] == "gpu0"
    assert acquired["request_id"] == "http-exclusive"
    assert acquired["free_bytes"] == 24_000
    assert result["lease_id"].startswith("device-lease-")
    assert ("evict", "alpha") in alpha.calls
    assert ("evict", "beta") in beta.calls
    assert alpha.calls.count(("reclaim",)) == 1
    assert beta.calls.count(("reclaim",)) == 1

    for refused in (result["ordinary"], result["wrong_owner"],
                    result["wrong_device"]):
        assert refused["granted"] is False
        assert "degraded" not in refused
    assert result["owner"]["granted"] is True
    assert result["owner"]["device_id"] == "gpu0"
    assert ("warm", "alpha") in alpha.calls

    assert result["heartbeat"] == {"ok": True}
    assert result["renewed_expiry"] == 1055.0
    assert result["released"] == result["repeated_release"] == {"ok": True}
    assert result["after_release_heartbeat"] == {"ok": False}
    assert result["shared"]["granted"] is True
    assert result["shared"]["device_id"] == "gpu0"
    assert ("warm", "beta") in beta.calls
    assert (tmp_path / "device-exclusivity.sqlite3").is_file()


def test_http_build_app_reopens_persistent_exclusive_store(tmp_path, monkeypatch):
    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    now = [1000.0]
    first_broker = _broker(
        [_Peer("http://alpha-old", "alpha", resident=False)], lambda: now[0])
    first_app = build_app(first_broker)

    async def exercise():
        async with _client(first_app) as client:
            acquired = await client.post("/admit", json=_exclusive_body())
        lease_id = acquired.json()["lease_id"]

        second_broker = _broker(
            [_Peer("http://alpha-new", "alpha", resident=False)], lambda: now[0])
        second_app = build_app(second_broker)
        async with _client(second_app) as client:
            heartbeat = await client.post(
                f"/lease/{lease_id}/heartbeat", json={"ttl_seconds": 50})
            ordinary = await client.post("/admit", json={
                "id": "ordinary-after-reopen", "kind": "alpha", "owner": "bob"})
            owner = await client.post("/admit", json={
                "id": "owner-after-reopen", "kind": "alpha", "owner": "alice",
                "device_lease_id": lease_id,
                "selector": {"device_id": "gpu0"}})
            released = await client.post(f"/lease/{lease_id}/release")
            record = second_broker.exclusive_store.get_lease(lease_id)
            return (acquired.json(), heartbeat.json(), ordinary.json(),
                    owner.json(), released.json(), record, second_broker)

    (acquired, heartbeat, ordinary, owner, released, record,
     second_broker) = asyncio.run(exercise())
    assert acquired["granted"] is True
    assert heartbeat == {"ok": True}
    assert ordinary["granted"] is False and "degraded" not in ordinary
    assert owner["granted"] is True and owner["device_id"] == "gpu0"
    assert released == {"ok": True}
    assert record["state"] == "released"
    assert second_broker.exclusive_store.active("gpu0") == []


def test_http_multi_device_leases_validate_every_owner_and_place_only_primary(tmp_path, monkeypatch):
    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    peer = _Peer("http://alpha", "alpha")
    meter = _Peer("http://gpu1-meter", "beta", resident=False)
    meter.device_id = "gpu1"
    broker = HostBroker([
        Device("gpu0", "node_d", capacity={"vram_bytes": 24_000}, reserved={"vram_bytes": 0}),
        Device("gpu1", "node_d", capacity={"vram_bytes": 24_000}, reserved={"vram_bytes": 0}),
    ], [peer, meter], clock=lambda: 1000.0)
    app = build_app(broker)

    async def exercise():
        async with _client(app) as client:
            first = await client.post("/admit", json=_exclusive_body("first"))
            second_body = _exclusive_body("second")
            second_body["selector"] = {"device_id": "gpu1"}
            second = await client.post("/admit", json=second_body)
            lease_ids = [first.json()["lease_id"], second.json()["lease_id"]]
            owner = await client.post("/admit", json={
                "id": "multi-owner", "kind": "alpha", "owner": "alice",
                "device_lease_ids": lease_ids})
            missing = await client.post("/admit", json={
                "id": "multi-missing", "kind": "alpha", "owner": "alice",
                "device_lease_ids": [lease_ids[0], "device-lease-missing"]})
            wrong_owner = await client.post("/admit", json={
                "id": "multi-wrong-owner", "kind": "alpha", "owner": "bob",
                "device_lease_ids": lease_ids})
            return first, second, owner, missing, wrong_owner

    first, second, owner, missing, wrong_owner = asyncio.run(exercise())
    assert first.json()["granted"] is second.json()["granted"] is True
    assert owner.json()["granted"] is True and owner.json()["device_id"] == "gpu0"
    assert missing.json()["granted"] is wrong_owner.json()["granted"] is False
    assert "degraded" not in owner.json()


def test_http_exclusive_input_errors_never_become_degraded_grants(
        tmp_path, monkeypatch):
    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    broker = _broker([], lambda: 1000.0)
    app = build_app(broker)

    async def exercise():
        async with _client(app) as client:
            non_boolean = await client.post("/admit", json={
                "kind": "alpha", "exclusive_device": 1,
                "selector": {"device_id": "gpu0"}, "min_free_bytes": 1})
            missing_minimum = await client.post("/admit", json={
                "kind": "alpha", "exclusive_device": True,
                "selector": {"device_id": "gpu0"}})
            boolean_minimum = await client.post("/admit", json={
                "kind": "alpha", "exclusive_device": True,
                "selector": {"device_id": "gpu0"}, "min_free_bytes": True})
            missing_device = await client.post("/admit", json={
                "kind": "alpha", "exclusive_device": True,
                "min_free_bytes": 1})
            unknown_heartbeat = await client.post(
                "/lease/device-lease-missing/heartbeat")
            unknown_release = await client.post(
                "/lease/device-lease-missing/release")
            return (non_boolean, missing_minimum, boolean_minimum, missing_device,
                    unknown_heartbeat, unknown_release)

    responses = asyncio.run(exercise())
    assert [response.status_code for response in responses[:3]] == [400, 400, 400]
    missing_device = responses[3].json()
    assert missing_device["granted"] is False
    assert missing_device["exclusive_device"] is True
    assert "degraded" not in missing_device
    assert responses[4].json() == responses[5].json() == {"ok": False}


def test_http_exclusive_wait_s_queues_behind_another_lease(tmp_path, monkeypatch):
    import time

    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    broker = _broker([_Peer("http://alpha", "alpha", resident=False)], time.monotonic)
    app = build_app(broker)

    async def exercise():
        async with _client(app) as client:
            first = (await client.post("/admit", json=_exclusive_body("first"))).json()
            refused = (await client.post(
                "/admit", json=_exclusive_body("no-wait", owner="bob"))).json()
            waiter = asyncio.create_task(client.post(
                "/admit", json={**_exclusive_body("waiter", owner="bob"), "wait_s": 10}))
            await asyncio.sleep(0.3)
            assert not waiter.done()
            await client.post(f"/lease/{first['lease_id']}/release")
            return first, refused, (await waiter).json()

    first, refused, waited = asyncio.run(exercise())
    assert first["granted"] is True
    assert refused["granted"] is False and refused["state"] == "other_owner"
    assert waited["granted"] is True and waited["request_id"] == "waiter"


# --- One arrival order per device across kinds (node-a, 2026-11-02/03).
# A drama3 TTS admission waited (wait_s) for a GPU held by back-to-back FLUX
# depth jobs. Each time a FLUX lease ended, the NEXT FLUX job — which arrived
# after the TTS request — took the device: its exclusive acquisition began the
# moment the lease ended and drained the TTS unit 1-3 s after the TTS grant
# warmed it, before the caller could use it. For 1.5 h every TTS call ended
# 503 "YakGrid grant did not warm this provider". ---

def _plain_peer(kind):
    return _Peer(f"http://{kind}", kind, resident=False)


def test_http_waiting_admission_outranks_a_later_exclusive_arrival(tmp_path, monkeypatch):
    import time

    from livestack_node import hostd

    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    monkeypatch.setenv("LIVESTACK_REPLAN_INTERVAL", "0")
    monkeypatch.setattr(hostd, "ADMIT_WAIT_POLL_S", 0.02)
    tts = _plain_peer("tts")
    broker = _broker([_Peer("http://alpha", "alpha", resident=False), tts], time.monotonic)
    broker.grant_hold_s = 0.5
    app = build_app(broker)
    done = {}

    async def timed(name, call):
        response = await call
        done[name] = time.monotonic()
        return response.json()

    async def exercise():
        async with _client(app) as client:
            first = (await client.post("/admit", json=_exclusive_body("flux-1"))).json()
            assert first["granted"] is True
            speech = asyncio.create_task(timed("tts", client.post(
                "/admit", json={"id": "tts-1", "kind": "tts", "owner": "voice", "wait_s": 4})))
            await asyncio.sleep(0.3)
            later = asyncio.create_task(timed("flux-2", client.post(
                "/admit", json={**_exclusive_body("flux-2", owner="bob"), "wait_s": 8})))
            await asyncio.sleep(0.3)
            assert not speech.done() and not later.done()
            await client.post(f"/lease/{first['lease_id']}/release")
            return await speech, await later

    speech, later = asyncio.run(exercise())
    # The request that waited longest is served first...
    assert speech["granted"] is True and speech["device_id"] == "gpu0"
    assert later["granted"] is True and later["request_id"] == "flux-2", later
    assert done["tts"] < done["flux-2"]
    # ...and the later exclusive arrival does not drain what it was granted
    # until the caller has had the grant hold to start using it.
    assert ("warm", "tts") in tts.calls
    assert done["flux-2"] - done["tts"] >= 0.4


def test_http_waiting_admission_queues_behind_an_earlier_exclusive_arrival(
        tmp_path, monkeypatch):
    import time

    from livestack_node import hostd

    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    monkeypatch.setenv("LIVESTACK_REPLAN_INTERVAL", "0")
    monkeypatch.setattr(hostd, "ADMIT_WAIT_POLL_S", 0.02)
    tts = _plain_peer("tts")
    broker = _broker([_Peer("http://alpha", "alpha", resident=False), tts], time.monotonic)
    app = build_app(broker)

    async def exercise():
        async with _client(app) as client:
            first = (await client.post("/admit", json=_exclusive_body("flux-1"))).json()
            later = asyncio.create_task(client.post(
                "/admit", json={**_exclusive_body("flux-2", owner="bob"), "wait_s": 8}))
            await asyncio.sleep(0.3)
            speech = asyncio.create_task(client.post(
                "/admit", json={"id": "tts-1", "kind": "tts", "owner": "voice", "wait_s": 0.8}))
            await asyncio.sleep(0.3)
            await client.post(f"/lease/{first['lease_id']}/release")
            return (await later).json(), (await speech).json()

    later, speech = asyncio.run(exercise())
    # FIFO both ways: the exclusive request arrived first, so it holds the
    # device and the later admission is still waiting when its budget ends.
    assert later["granted"] is True
    assert speech["granted"] is False
    assert ("warm", "tts") not in tts.calls


def test_http_lease_holders_own_admission_never_yields_to_exclusive_waiters(
        tmp_path, monkeypatch):
    # node-a, 2026-11-03: a FLUX request held both GPUs' leases; a
    # later request queued for them. The holder's own unit load (an admission
    # carrying its device_lease_ids and the caller's wait_s) yielded to that
    # older exclusive arrival, which was waiting for the holder: neither moved
    # for 37 min, until the waiter's 3600 s window ran out.
    import time

    from livestack_node import hostd

    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    monkeypatch.setenv("LIVESTACK_REPLAN_INTERVAL", "0")
    monkeypatch.setattr(hostd, "ADMIT_WAIT_POLL_S", 0.02)
    alpha = _Peer("http://alpha", "alpha", resident=False)
    broker = _broker([alpha], time.monotonic)
    broker.grant_hold_s = 0.2
    app = build_app(broker)

    async def exercise():
        async with _client(app) as client:
            first = (await client.post("/admit", json=_exclusive_body("flux-1"))).json()
            later = asyncio.create_task(client.post(
                "/admit", json={**_exclusive_body("flux-2", owner="bob"), "wait_s": 8}))
            await asyncio.sleep(0.3)
            started = time.monotonic()
            work = (await client.post("/admit", json={
                "id": "flux-1-load", "kind": "alpha", "owner": "alice",
                "device_lease_ids": [first["lease_id"]], "wait_s": 3})).json()
            waited = time.monotonic() - started
            await client.post(f"/lease/{first['lease_id']}/release")
            return work, waited, (await later).json()

    work, waited, later = asyncio.run(exercise())
    assert work["granted"] is True and work["device_id"] == "gpu0"
    assert waited < 1.0
    assert ("warm", "alpha") in alpha.calls
    # The waiter still gets the device once the holder is done.
    assert later["granted"] is True and later["request_id"] == "flux-2", later


def test_http_a_busy_tenants_own_admission_passes_the_drain_waiting_for_it(
        tmp_path, monkeypatch):
    # node-a, 2026-11-04: drama3 counted a TTS job as in flight from
    # the moment it accepted it, then asked hostd to run it. A FLUX drain of
    # the card waited on that `busy` while fencing the card against the very
    # admission that would end it: 118 refusals in 59 min, both GPUs idle.
    import time

    from livestack_node import hostd

    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    monkeypatch.setenv("LIVESTACK_REPLAN_INTERVAL", "0")
    monkeypatch.setattr(hostd, "ADMIT_WAIT_POLL_S", 0.02)

    class _Tenant(_Peer):
        busy = True

        def placements(self):
            return ([Placement(self.unit.kind, self.device_id, loaded_at=0.0, busy=self.busy)]
                    if self._resident else [])

    tts = _Tenant("http://tts", "tts")
    beta = _Peer("http://beta", "beta", resident=False)
    broker = _broker([_Peer("http://alpha", "alpha", resident=False), tts, beta], time.monotonic)
    broker.grant_hold_s = 0.2
    app = build_app(broker)

    async def exercise():
        async with _client(app) as client:
            flux = asyncio.create_task(client.post(
                "/admit", json={**_exclusive_body("flux"), "wait_s": 8}))
            await asyncio.sleep(0.3)
            assert broker.exclusive_store.get("flux")["state"] == "draining"
            speech = (await client.post("/admit", json={
                "id": "tts-job", "kind": "tts", "owner": "voice"})).json()
            other = (await client.post("/admit", json={
                "id": "beta-job", "kind": "beta", "owner": "someone"})).json()
            tts.busy = False                      # the job ran and finished
            return speech, other, (await flux).json()

    speech, other, flux = asyncio.run(exercise())
    assert speech["granted"] is True and speech["device_id"] == "gpu0"
    assert other["granted"] is False          # the fence still holds for everyone else
    assert ("warm", "beta") not in beta.calls
    assert flux["granted"] is True and ("evict", "tts") in tts.calls


# Ported from the zz-tower0 broker build (2026-12-02): kindless exclusive admit + cancel.
def test_http_cancel_before_begin_prevents_late_drain(tmp_path, monkeypatch):
    monkeypatch.setenv('LIVESTACK_LEDGER_DIR', str(tmp_path))
    broker = _broker([_Peer('http://meter', 'alpha', resident=False)], lambda: 1000.0)
    app = build_app(broker)
    async def exercise():
        async with _client(app) as client:
            cancelled = await client.post('/device-requests/late/cancel', json={'owner': 'alice'})
            assert cancelled.json() == {'ok': True}
            answer = (await client.post('/admit', json=_exclusive_body('late'))).json()
            assert answer['granted'] is False and 'cancelled' in answer['reason']
            assert not broker.exclusive_store.active()
    asyncio.run(exercise())


def test_an_exclusive_request_may_name_no_kind(tmp_path, monkeypatch):
    # `exclusive_run` (zz-tower0 histo training) claims a card, not a unit: kind "".
    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    broker = _broker([_Peer("http://meter", "alpha", resident=False)], lambda: 1000.0)
    app = build_app(broker)

    async def exercise():
        async with _client(app) as client:
            answer = (await client.post("/admit", json={**_exclusive_body("kindless"), "kind": ""})).json()
            assert answer["granted"] is True and answer["lease_id"].startswith("device-lease-")
            status = (await client.get("/status")).json()
            assert [l["device_id"] for l in status["device_leases"]] == ["gpu0"]
            assert (await client.post("/lease/" + answer["lease_id"] + "/heartbeat",
                                      json={"ttl_seconds": 120})).json() == {"ok": True}
            assert (await client.post("/lease/" + answer["lease_id"] + "/release")).json() == {"ok": True}
    asyncio.run(exercise())


def test_drain_evicts_the_node_that_holds_a_unit_two_nodes_offer(tmp_path, monkeypatch):
    # zz-tower0, 2027-01-01: polyasr and its first-speaker service both offer
    # `asr_first_speaker`. The eviction went to the one without it, freed nothing and was
    # repeated until the lease timed out. The card also has a meter, which has no `reclaim`.
    from livestack_node.hostbroker import LocalDeviceMeterPeer

    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    idle = _Peer("http://polyasr", "asr_first_speaker", resident=False)
    holder = _Peer("http://first-speaker", "asr_first_speaker")
    idle.siblings = (holder,)
    meter = LocalDeviceMeterPeer.__new__(LocalDeviceMeterPeer)
    meter.base, meter.host_id, meter.device_id = "local-meter://gpu0", "node_d", "gpu0"
    meter._read = lambda key: {"vram_bytes": 24_000 - (4_000 if holder._resident and key == "free" else 0)}
    broker = _broker([idle, holder, meter], lambda: 1000.0)
    app = build_app(broker)

    async def exercise():
        async with _client(app) as client:
            return (await client.post("/admit", json={**_exclusive_body("whole-card"), "kind": ""})).json()

    grant = asyncio.run(exercise())
    assert ("evict", "asr_first_speaker") in holder.calls and idle.calls.count(("evict", "asr_first_speaker")) == 0
    assert grant["granted"] is True, grant
