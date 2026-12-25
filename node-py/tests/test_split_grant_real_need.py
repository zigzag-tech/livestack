"""A split grant covers the unit's real need, on cards nothing else was promised.

xc-tower-ubuntu 2026-12-02 08:01-08:15 EST: FLUX.2 depth (declared 38 GB, split over
two 24 GB cards) was granted a46c4c2e 23.77 GB + 4bac2869 15.77 GB. Its worker keeps
4 GiB free on the primary and 1 GiB on the other, so the 36.4 GB transformer had 34.2 GB
and the load was refused after 7 minutes; the facade's retry was granted the same split
from the same in-flight record and refused again. The same second, a plan made 0.23 s
earlier had given the primary card to flash_next (exclusive): two admissions planned on
one snapshot. And the second attempt, 102 s old, was evicted as a 574 s-old load."""
import json
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path

import pytest

from livestack_node.grant import GrantTooSmall
from livestack_node.hostbroker import HostBroker, IN_FLIGHT_SETTLE_S
from livestack_node.imagegen.runtime import (GIB, DepthConfigurationError, GrantedCardsTooSmall,
                                             granted_memory, granted_need)
from livestack_node.planner import (Defer, Device, Evict, Placement, PlannerPolicy, Request,
                                    Unit, WorldState, plan)
from livestack_node.process_node import ProcessNode

from test_hostbroker import FakePeer


# -- the worker says what it needs ---------------------------------------------

def test_the_need_covers_the_weights_each_cards_margin_and_a_block_per_card():
    held, block = 36_389_000_000, 900_000_000
    need = granted_need({"strategy": "granted"}, held, block, 2)
    assert need == held + 4 * GIB + 1 * GIB + 2 * block
    # Granted that much, split any way the planner splits it, the transformer has its
    # room plus a block per card after the margins.
    env = {"LIVESTACK_DEVICE_IDS": json.dumps(["a", "b"]),
           "LIVESTACK_DEVICE_BUDGETS": json.dumps({"a": {"vram_bytes": need - 15 * GIB},
                                                   "b": {"vram_bytes": 15 * GIB}})}
    assert sum(granted_memory({"strategy": "granted"}, env).values()) == held + 2 * block


def test_the_refusal_is_both_a_configuration_error_and_a_grant_too_small():
    err = GrantedCardsTooSmall("placement=gpu refused", {"vram_bytes": 43e9})
    assert isinstance(err, DepthConfigurationError) and isinstance(err, GrantTooSmall)
    assert err.needs == {"vram_bytes": 43_000_000_000}


def test_the_worker_facade_answers_a_too_small_grant_with_507_and_the_need():
    pytest.importorskip("fastapi")
    httpx = pytest.importorskip("httpx")
    import asyncio
    from fastapi import FastAPI
    from livestack_node import ManagedUnit, attach, noop_free

    def refuse():
        raise GrantedCardsTooSmall("does not fit", {"vram_bytes": 43_000_000_000})

    app = FastAPI()
    attach(app, host_id="h", kind="imagegen",
           units={"flux": ManagedUnit("flux", loader=refuse, freer=noop_free)},
           idle_seconds=120, coload=True, gpu_call=lambda fn: fn())

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://t") as c:
            return await c.post("/livestack/model/warm", json={"unit": "flux"})

    r = asyncio.run(scenario())
    assert r.status_code == 507
    assert r.json()["detail"]["needs"] == {"vram_bytes": 43_000_000_000}


# -- the process node learns it -------------------------------------------------

WORKER = r'''
import json,sys
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
resident=[]
class Handler(BaseHTTPRequestHandler):
 def log_message(self,*a): pass
 def do_GET(self):
  self.send_response(200);self.end_headers();self.wfile.write(json.dumps({'resident':resident}).encode())
 def do_POST(self):
  data=json.loads(self.rfile.read(int(self.headers.get('Content-Length','0'))) or b'{}')
  if self.path.endswith('/warm'):
   if (data.get('budget') or {}).get('vram_bytes', 0) < 5000:
    self.send_response(507);self.end_headers()
    self.wfile.write(json.dumps({'detail':{'error':'too small','needs':{'vram_bytes':5000}}}).encode());return
   resident.append(data['unit'])
  self.send_response(200);self.end_headers();self.wfile.write(json.dumps({'resident':resident}).encode())
ThreadingHTTPServer(('127.0.0.1',int(sys.argv[1])),Handler).serve_forever()
'''


class LearnedNeedTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        script = Path(self.temp.name) / 'worker.py'
        script.write_text(WORKER)
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            port = s.getsockname()[1]
        self.cfg = dict(host_id='private-host', node_id='private-host:1', kind='imagegen',
                        device_id='private-host/gpu0', port=0, worker_port=port,
                        argv=[sys.executable, str(script), str(port)], env={},
                        units=[{'kind': 'flux', 'footprint': {'vram_bytes': 3000}, 'attributes': {}}],
                        default_unit='flux', idle_seconds=60, start_timeout=5, stop_timeout=2,
                        footprints_file=str(Path(self.temp.name) / 'fp.jsonl'))
        self.node = ProcessNode(self.cfg)
        self.addAsyncCleanup(self.node.close)

    async def flux_row(self, node=None):
        return next(u for u in (await (node or self.node).residence())['units'] if u['kind'] == 'flux')

    async def test_a_refused_grant_raises_the_footprint_and_survives_a_restart(self):
        with self.assertRaises(Exception):
            await self.node.warm('flux', budget={'vram_bytes': 3000})
        row = await self.flux_row()
        self.assertEqual(row['footprint']['vram_bytes'], 5000)
        self.assertEqual(row['footprint_source'], 'worker-need')
        self.assertIs(row['loading'], False)
        again = ProcessNode(self.cfg)
        self.addAsyncCleanup(again.close)
        self.assertEqual((await self.flux_row(again))['footprint']['vram_bytes'], 5000)
        # A new declaration replaces what was learned against the old one.
        cfg = {**self.cfg, 'units': [{'kind': 'flux', 'footprint': {'vram_bytes': 4000}, 'attributes': {}}]}
        changed = ProcessNode(cfg)
        self.addAsyncCleanup(changed.close)
        self.assertEqual((await self.flux_row(changed))['footprint']['vram_bytes'], 4000)

    async def test_a_need_learned_during_the_grant_is_not_loaded_under_it_again(self):
        # 08:09:41: the facade's retry loaded under the grant the failed load had been given.
        import livestack_node.process_node as pn
        pn.GRANT_RETRY_POLL_S = 0.01
        grants = []

        async def admit(unit):
            fp = self.node.rows['flux']['footprint']['vram_bytes']   # what the plan is for
            grants.append(fp)
            if len(grants) == 1:    # the broker dispatches its warm before it answers
                try:
                    await self.node.warm('flux', budget={'vram_bytes': fp})
                except Exception:
                    pass
            return {'granted': True, 'device_id': 'private-host/gpu0', 'budget': {'vram_bytes': fp}}
        self.node.admit = admit
        token = await self.node.begin('flux')
        self.assertEqual(grants, [3000, 5000])
        self.assertIn('flux', self.node.resident)
        self.node.finish(token)

    async def test_a_load_reports_loading_while_it_runs(self):
        seen = {}
        real = self.node._request

        async def spy(method, path, **kw):
            if path.endswith('/warm'):
                seen['row'] = await self.flux_row()
            return await real(method, path, **kw)
        self.node._request = spy
        await self.node.warm('flux', budget={'vram_bytes': 9000})
        self.assertIs(seen['row']['loading'], True)
        self.assertIs((await self.flux_row())['loading'], False)


# -- the broker: one plan at a time, and a load that ended is over --------------

class SettledPeer(FakePeer):
    """A process node: its warm is accepted and runs on; it can report the load over."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.settled = frozenset()

    def warm(self, kind, device=None, budget=None, **_):
        self.calls.append(("warm", kind))

    def settled_absent(self):
        return self.settled


def test_two_admissions_planned_together_do_not_promise_one_card_twice():
    card = Device("gpu1", "h", {"vram_bytes": 24.0})
    old = Unit("tts", {"vram_bytes": 19.0}, priority=30, min_residency_s=0.0)
    llm = Unit("llm", {"vram_bytes": 22.0}, priority=30)
    img = Unit("img", {"vram_bytes": 20.0}, priority=30)
    tts = FakePeer("h", "gpu1", old, resident=True)
    a, b = SettledPeer("h", "gpu1", llm), SettledPeer("h", "gpu1", img)
    broker = HostBroker([card], [tts, a, b], clock=lambda: 1000.0)
    inside, release = threading.Event(), threading.Event()

    def slow_evict(kind):                     # the 0.23 s between the two plans
        tts.calls.append(("evict", kind))
        if not inside.is_set():
            inside.set()
            release.wait(5)
        tts._resident = False
    tts.evict = slow_evict
    first = threading.Thread(target=broker.plan_and_apply,
                             args=([Request("r-llm", "llm", created_at=1000.0)],))
    first.start()
    assert inside.wait(5)
    second = broker.plan_and_apply([Request("r-img", "img", created_at=1000.0)])
    release.set()
    first.join(5)
    assert ("warm", "llm") in a.calls
    assert ("warm", "img") not in b.calls, "the card was already promised to llm"
    assert [d.request_id for d in second.of(Defer)] == ["r-img"]


def test_a_load_its_node_reports_over_stops_holding_the_card_and_is_planned_afresh():
    card = Device("gpu0", "h", {"vram_bytes": 24.0})
    img = Unit("img", {"vram_bytes": 20.0}, priority=30)
    peer = SettledPeer("h", "gpu0", img)
    clock = {"t": 1000.0}
    broker = HostBroker([card], [peer], clock=lambda: clock["t"])
    broker.plan_and_apply([Request("r1", "img", created_at=clock["t"])])
    assert peer.calls == [("warm", "img")] and broker._in_flight
    peer.settled = frozenset({"img"})
    clock["t"] += IN_FLIGHT_SETTLE_S / 2          # the warm may not have reached it yet
    broker.plan_and_apply([])
    assert broker._in_flight
    clock["t"] += IN_FLIGHT_SETTLE_S              # the warm ended without arriving
    broker.plan_and_apply([Request("r2", "img", created_at=clock["t"])])
    assert peer.calls == [("warm", "img"), ("warm", "img")]
    assert next(iter(broker._in_flight.values()))[0] == clock["t"], "a fresh load, a fresh clock"


# -- the eviction rule ----------------------------------------------------------

CARD1 = Device("gpu1", "h", {"vram_bytes": 24.0})
IMG = Unit("img", {"vram_bytes": 20.0}, priority=30, serve_grace_s=60.0)
LLM = Unit("llm", {"vram_bytes": 22.0}, priority=10)


def plan_llm_over(placement, now, budget):
    return plan(WorldState(
        devices=(CARD1,), units={"img": IMG, "llm": LLM}, placements=(placement,),
        requests=(Request("r", "llm", created_at=now, wait_budget_s=budget),), now=now),
        PlannerPolicy(unserved_protect_s=600.0))


def test_a_load_still_arriving_is_not_given_up_for_an_impatient_request():
    # 09:10:04 and 08:43:30: FLUX loads 4 and 7 min in, evicted by flash_next requests
    # with under 60 s of budget left. Only the unserved cap ends an arriving load.
    arriving = Placement("img", "gpu1", loaded_at=1000.0, loading=True, served=False)
    assert not plan_llm_over(arriving, 1250.0, budget=10.0).of(Evict)
    assert [e.kind for e in plan_llm_over(arriving, 1601.0, budget=10.0).of(Evict)] == ["img"]


def test_a_resident_near_its_unserved_cap_is_weighed_by_what_is_left_of_it():
    # 08:11:23: 26 s left of the 600 s cap, weighed as a 60 s wait against 59.66 s.
    unserved = Placement("img", "gpu1", loaded_at=1000.0, served=False)
    assert not plan_llm_over(unserved, 1574.0, budget=59.66).of(Evict)
    assert [e.kind for e in plan_llm_over(unserved, 1250.0, budget=30.0).of(Evict)] == ["img"]
