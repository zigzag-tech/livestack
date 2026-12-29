"""Private real-process fixture: no GPU, production service or model weights."""
import asyncio
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
import unittest.mock
from contextlib import contextmanager
from threading import Event

import httpx
from fastapi.testclient import TestClient as FastAPITestClient

from livestack_node.process_node import ProcessNode, create_app


class SessionClient(FastAPITestClient):
    """Deliver the disconnect before TestClient cancels a running handler.

    A final frame or even a server close is visible before the handler has
    joined its backend tasks. Cancelling during that cleanup can raise a
    CancelledError in TestClient.__exit__ or hide a leaked admission.
    Each fixture uses one session at a time, including the resume case.
    """

    def __init__(self, app):
        self.finished = Event()

        async def tracked(scope, receive, send):
            try:
                await app(scope, receive, send)
            finally:
                if scope["type"] == "websocket":
                    self.finished.set()

        super().__init__(tracked)

    @contextmanager
    def websocket_connect(self, *args, **kwargs):
        self.finished.clear()
        with super().websocket_connect(*args, **kwargs) as ws:
            yield ws
            ws.close()
            if not self.finished.wait(5):
                raise AssertionError("websocket handler did not finish after disconnect")


WORKER = r'''
import json,sys,time
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
resident=[]
class Handler(BaseHTTPRequestHandler):
 def log_message(self,*a): pass
 def do_GET(self):
  body={'resident':resident,'units':[{'kind':'asr','resident':'asr' in resident}], 'pid':__import__('os').getpid()}
  self.send_response(200);self.end_headers();self.wfile.write(json.dumps(body).encode())
 def do_POST(self):
  data=self.rfile.read(int(self.headers.get('Content-Length','0')))
  if self.path=='/trickle':
   self.send_response(200);self.end_headers()
   for _ in range(40):
    try:self.wfile.write(b'x');self.wfile.flush();time.sleep(.05)
    except OSError:return
   return
  if self.path=='/hang':
   import select
   for _ in range(100):
    if select.select([self.connection],[],[],.05)[0] and not self.connection.recv(1):
     open(__file__+'.cut','w').write('cut');return
   self.send_response(200);self.end_headers();self.wfile.write(b'{}');return
  if self.path.endswith('/warm'): resident.append(json.loads(data)['unit'])
  elif self.path.endswith('/evict'): resident.clear()
  elif self.path=='/slow': time.sleep(.3)
  self.send_response(200);self.end_headers();self.wfile.write(json.dumps({'resident':resident,'bytes':len(data)}).encode())
ThreadingHTTPServer(('127.0.0.1',int(sys.argv[1])),Handler).serve_forever()
'''


class ProcessNodeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        script = Path(self.temp.name) / 'worker.py'
        script.write_text(WORKER)
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            port = s.getsockname()[1]
        self.cfg = dict(host_id='private-host', node_id='private-node', kind='polyasr',
                        device_id='private-host/gpu0', port=0, worker_port=port,
                        argv=[sys.executable, str(script), str(port)], env={},
                        units=[{'kind':'asr','footprint':{'vram_bytes':100},'attributes':{}}],
                        default_unit='asr', idle_seconds=1, start_timeout=5, stop_timeout=2)
        self.node = ProcessNode(self.cfg)
        self.addAsyncCleanup(self.node.close)

    async def test_operator_hold_prevents_warm_and_reports_not_ready(self):
        self.node.config['admission_hold']='broker retirement qualification required'
        self.assertFalse((await self.node.capability())['ready'])
        from fastapi import HTTPException
        with self.assertRaises(HTTPException):await self.node.warm('asr')
        self.assertIsNone(self.node.process)

    async def test_boot_is_cpu_only_and_has_no_worker(self):
        self.assertIsNone(self.node.process)
        self.assertEqual((await self.node.capability())['resident'], [])
        self.assertNotIn('torch', sys.modules)
        self.assertNotIn('mlx.core', sys.modules)

    async def test_warm_then_evict_reaps_the_gpu_process(self):
        await self.node.warm('asr')
        child = self.node.process
        self.assertIsNotNone(child)
        self.assertIn('asr', (await self.node.capability())['resident'])
        await self.node.evict('asr')
        self.assertIsNotNone(child.returncode)
        self.assertIsNone(self.node.process)
        self.assertEqual((await self.node.capability())['resident'], [])

    async def test_own_node_drain_returns_retry_to_caller_without_holding_shutdown(self):
        from fastapi import HTTPException
        self.node.config['announce_url'] = 'http://worker:8766/livestack'
        fence = {'granted':False, 'draining':True, 'retry_after_s':5,
                 'draining_node':'http://worker:8766/livestack/'}
        admit = unittest.mock.AsyncMock(return_value=fence)
        self.node.admit = admit
        with self.assertRaises(HTTPException) as error:
            await asyncio.wait_for(self.node.begin('asr', wait_s=120), timeout=1)
        self.assertEqual(error.exception.status_code, 503)
        self.assertEqual(error.exception.headers['Retry-After'], '5')
        self.assertEqual(admit.await_count, 1)
        self.assertIsNone(self.node.process)

    async def test_broker_and_other_node_drains_still_retry(self):
        from fastapi import HTTPException
        self.node.config['announce_url'] = 'http://worker:8766/livestack'
        fence = {'granted':False, 'draining':True, 'retry_after_s':0.01}
        admit = unittest.mock.AsyncMock(side_effect=[
            fence, dict(fence, draining_node='http://worker:8767/livestack'), {'granted':False}])
        self.node.admit = admit
        with self.assertRaises(HTTPException):
            await self.node.begin('asr', wait_s=1)
        self.assertEqual(admit.await_count, 3)

    async def test_cold_refusal_spaces_repeated_immediate_admissions(self):
        self.node.refusal_delay_s = 5
        admit = unittest.mock.AsyncMock(return_value={'granted':False, 'reason':'card occupied'})
        self.node.admit = admit
        async def refused(unit, **kwargs):
            with self.assertRaises(Exception) as caught:
                await self.node.begin(unit, **kwargs)
            self.assertEqual(caught.exception.status_code, 503)
            return caught.exception
        await refused('asr')
        retry = await refused('asr')
        self.assertEqual(admit.await_count, 1)
        self.assertEqual(retry.headers['Retry-After'], '5')
        await refused('other')
        await refused('asr', wait_s=1)
        self.assertEqual(admit.await_count, 3)
        self.node.refused_until['asr'] = 0
        await refused('asr')
        self.assertEqual(admit.await_count, 4)

    async def test_denied_or_degraded_admission_never_starts_worker(self):
        import livestack_node.process_node as pn
        pn.GRANT_RETRY_POLL_S = 0.01
        self.node.config['grant_retry_s'] = 0.05   # a degraded answer is asked again within it
        for decision in [{'granted':False}, {'granted':True,'degraded':'broker fault'}]:
            async def admit(_unit, answer=decision): return answer
            self.node.admit = admit
            app = create_app(self.node)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://private') as c:
                response = await c.post('/v1/audio/transcriptions',content=b'audio')
                self.assertEqual(response.status_code, 503)
            self.assertIsNone(self.node.process)

    async def test_a_grant_for_a_unit_the_broker_thinks_resident_warms_it_instead_of_refusing(self):
        # Observed 2026-11-06: the facade reclaimed an idle worker; the broker still
        # remembered the unit resident, granted without dispatching a warm, and the
        # session was refused "grant did not warm this provider".
        async def admit(unit): return {'granted':True,'device_id':self.cfg['device_id']}   # no warm dispatched
        self.node.admit = admit
        self.assertIsNone(self.node.process)
        token = await self.node.begin('asr')
        self.assertIsNotNone(self.node.process)
        self.assertIn('asr', self.node.resident)
        self.assertIn(token, self.node.holds)
        self.node.finish(token)

    async def test_a_grant_whose_warm_fails_is_asked_for_again_and_served(self):
        # xc-tower-ubuntu 2026-12-02: FLUX depth's load ran out of GPU memory on a card
        # other units still held, and the painting was refused "grant did not warm this
        # provider" twice, though the broker would have made room on a second ask.
        import livestack_node.process_node as pn
        pn.GRANT_RETRY_POLL_S = 0.01
        asks = []
        async def admit(unit):
            asks.append(unit)
            return {'granted':True,'device_id':self.cfg['device_id']}
        self.node.admit = admit
        real = self.node._warm_locked
        calls = {'n': 0}
        async def warm(*a, **k):
            calls['n'] += 1
            if calls['n'] == 1:
                raise RuntimeError('CUDA out of memory')
            return await real(*a, **k)
        self.node._warm_locked = warm
        token = await self.node.begin('asr')
        self.assertEqual(len(asks), 2)
        self.assertIn('asr', self.node.resident)
        self.node.finish(token)

    async def test_a_grant_made_stale_by_an_eviction_is_asked_for_again_not_loaded_under(self):
        # zz-leaky 2026-12-21: align's grant was answered, then a diarize warm on the same
        # worker evicted align and the broker gave the room to qwen4_35b. align, loaded
        # back under its earlier grant, ran out of GPU memory mid-request.
        import livestack_node.process_node as pn
        pn.GRANT_RETRY_POLL_S = 0.01
        asks = []
        async def admit(unit):
            asks.append(unit)
            if len(asks) == 1:
                await self.node.warm('asr')     # the warm the broker dispatched for this grant
                await self.node.evict('asr')    # ... then another load took the card
            return {'granted':True,'device_id':self.cfg['device_id']}
        self.node.admit = admit
        token = await self.node.begin('asr')
        self.assertEqual(len(asks), 2)          # the stale grant was not used
        self.assertIn('asr', self.node.resident)
        self.node.finish(token)

    async def test_a_degraded_answer_is_asked_again_while_the_caller_can_wait(self):
        # xc-tower-ubuntu 2026-12-04: the broker's planning faulted (an evict it made for a
        # FLUX painting timed out) and it answered degraded; the facade refused a painting
        # that could wait an hour. It asks again within the window and is served.
        import livestack_node.process_node as pn
        pn.GRANT_RETRY_POLL_S = 0.01
        answers = [{'granted':True,'degraded':'TimeoutError: timed out','device_id':None},
                   {'granted':True,'device_id':self.cfg['device_id']}]
        ids = []
        async def admit(unit, *a):
            ids.append(pn._ADMIT_ID.get())
            return answers.pop(0)
        self.node.admit = admit
        token = await self.node.begin('asr', wait_s=60)
        self.assertEqual(answers, [])
        self.assertEqual(len(set(ids)), 1)        # one request id for every ask
        self.assertIn('asr', self.node.resident)
        self.node.finish(token)

    async def test_a_refusal_names_the_request_the_broker_saw(self):
        import livestack_node.process_node as pn
        seen = []
        async def admit(unit, *a):
            seen.append(pn._ADMIT_ID.get())
            return {'granted':False,'reason':'the planner could not place it on any device'}
        self.node.admit = admit
        with self.assertRaises(Exception) as caught:
            await self.node.begin('asr')
        detail = str(getattr(caught.exception, 'detail', caught.exception))
        self.assertIn(f'(request {seen[0]})', detail)

    async def test_a_grant_that_never_warms_is_a_503_once_the_window_ends(self):
        import livestack_node.process_node as pn
        pn.GRANT_RETRY_POLL_S = 0.01
        self.node.config['grant_retry_s'] = 0.05
        async def admit(unit): return {'granted':True,'device_id':self.cfg['device_id']}
        self.node.admit = admit
        async def warm(*a, **k): raise RuntimeError('CUDA out of memory')
        self.node._warm_locked = warm
        with self.assertRaises(Exception) as caught:
            await self.node.begin('asr')
        self.assertIn('did not warm', str(getattr(caught.exception, 'detail', caught.exception)))

    async def test_the_residence_report_says_its_owner_vouches_for_absence(self):
        report = await self.node.residence()
        self.assertEqual(report['residence_authority'], 'owner')
        self.assertTrue(all(not u['resident'] for u in report['units']))

    async def test_refusal_carries_the_planner_reason_and_busy_device_reports_not_ready(self):
        async def admit(_unit): return {'granted':False,'defer_reason':'device held by an image job'}
        self.node.admit = admit
        app = create_app(self.node)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://private') as c:
            response = await c.post('/v1/audio/transcriptions',content=b'audio')
            self.assertEqual(response.status_code, 503)
            self.assertIn('device held by an image job', response.json()['detail'])
            self.assertEqual(response.headers['retry-after'], '30')
            # Positive control: with no lease the same node is ready and healthy.
            self.assertEqual((await c.get('/health')).status_code, 200)
            lease = {'device_id':self.cfg['device_id'],'state':'exclusive','owner':'harmony-image'}
            class R:
                def raise_for_status(self): pass
                def json(self): return {'device_leases':[lease]}
                status_code = 200
            asked = []
            async def get(url, *_a, **_k):
                asked.append(url)
                return R()
            self.node.http.get = get
            self.node._busy = (-10.0, None)
            cap = await self.node.capability()
            self.assertFalse(cap['ready'])
            self.assertIn('harmony-image', cap['detail'])
            self.assertIn('harmony-image', cap['device_busy'])
            # never /fleet: /fleet probes every node's capability, which asked /fleet again
            self.assertTrue(asked and all(u.endswith('/harmony/device-leases') for u in asked))
            health = await c.get('/health')
            self.assertEqual(health.status_code, 503)
            self.assertEqual(health.json()['status'], 'device_busy')

    async def test_two_callers_use_a_grant_and_busy_work_blocks_eviction(self):
        grants = []
        async def admit(unit):
            grants.append(unit)
            await self.node.warm(unit)
            return {'granted':True,'device_id':self.cfg['device_id']}
        self.node.admit = admit
        app = create_app(self.node)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://private') as a:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://private') as b:
                pending = asyncio.create_task(a.post('/slow',content=b'one'))
                for _ in range(100):
                    if self.node.active: break
                    await asyncio.sleep(.01)
                eviction = await b.post('/livestack/model/evict',json={'unit':'asr'})
                self.assertEqual(eviction.status_code,409)
                second = await b.post('/v1/audio/transcriptions',content=b'two')
                self.assertEqual(second.status_code,200)
                self.assertEqual((await pending).status_code,200)
        self.assertEqual(grants,['asr','asr'])
        self.assertEqual(self.node.active,0)

    async def test_a_hold_never_outlives_the_request_that_took_it(self):
        async def admit(unit):
            await self.node.warm(unit)
            return {'granted':True,'device_id':self.cfg['device_id']}
        self.node.admit=admit
        await self.node.begin('asr')
        self.assertEqual(self.node.active,1)
        self.assertTrue((await self.node.residence())['units'][0]['busy'])
        async def request_that_skips_its_cleanup():await self.node.begin('asr')
        await asyncio.create_task(request_that_skips_its_cleanup())
        self.assertEqual(self.node.active,1,'only the live request is in flight')
        self.node.holds.clear()
        self.assertFalse((await self.node.residence())['units'][0]['busy'])

    async def test_client_gone_mid_response_releases_its_hold_while_the_sweep_holds_the_lock(self):
        # node-a, 2026-11-03: a hold leaked this way reported asr
        # busy over an idle worker for hours and blocked exclusive admission.
        import uvicorn
        async def admit(unit):
            await self.node.warm(unit)
            return {'granted':True,'device_id':self.cfg['device_id']}
        self.node.admit=admit
        self.node.config['announce_brokers']=[]
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            port = s.getsockname()[1]
        server=uvicorn.Server(uvicorn.Config(create_app(self.node),host='127.0.0.1',port=port,
                                             log_level='error',lifespan='off'))
        serving=asyncio.create_task(server.serve())
        async def stop():
            server.should_exit=True
            await serving
        self.addAsyncCleanup(stop)
        while not server.started:await asyncio.sleep(.02)
        async def sweep_polling_the_worker():
            async with self.node.lock:await asyncio.sleep(.5)
        async with httpx.AsyncClient() as c:
            async with c.stream('POST',f'http://127.0.0.1:{port}/trickle',content=b'audio') as r:
                async for _ in r.aiter_raw():break
                self.assertEqual(len(self.node.holds),1)
                sweep=asyncio.create_task(sweep_polling_the_worker())
                await asyncio.sleep(0)
        await sweep
        await asyncio.sleep(.2)
        self.assertEqual(self.node.holds,{},'the hold is returned by its request, not pruned later')

    async def test_a_caller_that_hangs_up_before_the_answer_cuts_the_worker_call(self):
        # node-a, 2026-11-07: the image gateway hung up on this facade
        # mid-FLUX.2 job; the facade kept waiting on the worker, so the worker
        # never saw its client go and generated 12-15 min more for nobody.
        import uvicorn
        async def admit(unit):
            await self.node.warm(unit)
            return {'granted':True,'device_id':self.cfg['device_id']}
        self.node.admit=admit
        self.node.config['announce_brokers']=[]
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            port = s.getsockname()[1]
        server=uvicorn.Server(uvicorn.Config(create_app(self.node),host='127.0.0.1',port=port,
                                             log_level='error',lifespan='off'))
        serving=asyncio.create_task(server.serve())
        async def stop():
            server.should_exit=True
            await serving
        self.addAsyncCleanup(stop)
        while not server.started:await asyncio.sleep(.02)
        marker=Path(self.temp.name)/'worker.py.cut'
        async with httpx.AsyncClient() as c:
            request=asyncio.create_task(c.post(f'http://127.0.0.1:{port}/hang',content=b'job',timeout=10))
            for _ in range(100):
                if self.node.holds:break
                await asyncio.sleep(.02)
            self.assertEqual(len(self.node.holds),1)
            request.cancel()
            await asyncio.gather(request,return_exceptions=True)
        for _ in range(150):
            if marker.exists():break
            await asyncio.sleep(.02)
        self.assertTrue(marker.exists(),'the worker never saw its caller go')
        await asyncio.sleep(.1)
        self.assertEqual(self.node.holds,{})

    async def test_idle_eviction_terminates_worker(self):
        await self.node.warm('asr')
        child = self.node.process
        self.node.last_used -= 2
        await self.node.sweep()
        self.assertIsNone(self.node.process)
        self.assertIsNotNone(child.returncode)

    async def test_idle_process_exit_clears_transient_poll_failure(self):
        from unittest.mock import AsyncMock
        await self.node.warm('asr')
        self.node.last_used-=2
        self.node._request=AsyncMock(side_effect=httpx.ReadTimeout('private timeout'))
        await self.node.sweep()
        self.assertIsNone(self.node.process)
        self.assertIsNone(self.node.last_error)

    async def test_dead_child_cannot_leave_a_phantom_busy_model(self):
        await self.node.warm('asr')
        self.node.last_child_report={'units':[{'kind':'asr','resident':True,'busy':True}]}
        self.node.process.kill();await self.node.process.wait()
        await self.node.capability()
        self.assertFalse(self.node._protected())
        await self.node.warm('asr')
        self.assertIn('asr',self.node.resident)

    async def test_child_death_is_observed_instead_of_stale_residency(self):
        await self.node.warm('asr')
        self.node.process.kill()
        await self.node.process.wait()
        self.assertEqual((await self.node.capability())['resident'], [])

    async def test_websocket_start_ack_does_not_allocate_gpu(self):
        self.node.config['admit_on']='first_audio'
        # The real synchronous client runs off the asyncio fixture thread.
        def request():
            with SessionClient(create_app(self.node)) as c:
                with c.websocket_connect('/ws/transcribe') as ws:
                    ws.send_json({'type':'start','protocol':1,'sessionId':'private-session'})
                    self.assertEqual(ws.receive_json(),{'type':'started','protocol':1,
                                                       'sessionId':'private-session','ackSeq':-1})
        await asyncio.to_thread(request)
        self.assertIsNone(self.node.process)

    async def test_resume_audio_lives_in_cpu_frontend_across_worker_eviction(self):
        await self.node.warm('asr')
        session=self.node.session('resume-session')
        frame=b'BASR'+bytes([1,1,0,0])+(0).to_bytes(8,'big')+b'audio'
        self.node.cache_frame(session,frame)
        await self.node.evict('asr')
        resumed=self.node.session('resume-session',True)
        self.assertEqual(resumed['frames'][0],frame)
        self.assertIsNone(self.node.process)

    async def test_resume_cache_is_bounded_and_sequence_rewrites_refused(self):
        s=self.node.session('session')
        frame=b'BASR'+bytes([1,1,0,0])+(3).to_bytes(8,'big')+b'audio'
        self.node.cache_frame(s,frame)
        with self.assertRaisesRegex(RuntimeError,'changed'):
            self.node.cache_frame(s,frame[:-1]+b'x')
        s['bytes']=64*1024*1024
        with self.assertRaisesRegex(RuntimeError,'capacity'):
            self.node.cache_frame(s,frame[:8]+(4).to_bytes(8,'big')+b'audio')

    async def test_real_websocket_replays_audio_and_context_after_worker_eviction(self):
        self.node.config['admit_on']='first_audio'
        script=Path(self.cfg['argv'][1])
        script.write_text("""
import json,sys
from fastapi import FastAPI,WebSocket
import uvicorn
app=FastAPI();resident=[]
@app.get('/livestack/residence')
def residence():return {'units':[{'kind':'asr','resident':'asr'in resident}]}
@app.post('/livestack/model/warm')
def warm():resident.append('asr');return {'resident':resident}
@app.post('/livestack/model/evict')
def evict():resident.clear();return {'resident':resident}
@app.websocket('/ws/transcribe')
async def ws(w:WebSocket):
 await w.accept();setup=await w.receive_json();await w.send_json({'type':'started'})
 frames={}
 try:
  while True:
   message=await w.receive()
   if message['type']=='websocket.disconnect':return
   if message.get('bytes'):
    frame=message['bytes'];frames[int.from_bytes(frame[8:16],'big')]=frame
    await w.send_json({'type':'ack','ackSeq':max(frames)})
   elif json.loads(message['text'])['type']=='stop':
    await w.send_json({'type':'final','text':setup.get('context'),'frames':len(frames)});return
 except Exception:pass
uvicorn.run(app,host='127.0.0.1',port=int(sys.argv[1]),log_level='error')
""")
        async def admit(unit):
            await self.node.warm(unit)
            return {'granted':True,'device_id':self.cfg['device_id']}
        self.node.admit=admit
        frame=b'BASR'+bytes([1,1,0,0])+(0).to_bytes(8,'big')+b'audio'
        def request():
            def frames(ws):
                # `warming` progress frames are advisory and may precede any reply.
                while True:
                    m=ws.receive_json()
                    if m['type']!='warming':return m
            with SessionClient(create_app(self.node))as c:
                with c.websocket_connect('/ws/transcribe')as ws:
                    ws.send_json({'type':'start','protocol':1,'sessionId':'replay','context':'private context'})
                    self.assertEqual(ws.receive_json()['type'],'started')
                    ws.send_bytes(frame);self.assertEqual(frames(ws)['ackSeq'],0)
                self.assertEqual(c.post('/livestack/model/evict',json={'unit':'asr'}).status_code,200)
                with c.websocket_connect('/ws/transcribe')as ws:
                    ws.send_json({'type':'resume','protocol':1,'sessionId':'replay'})
                    self.assertEqual(ws.receive_json()['type'],'resumed')
                    ws.send_json({'type':'stop'})
                    self.assertEqual(frames(ws)['type'],'ack')
                    self.assertEqual(frames(ws),{'type':'final','text':'private context','frames':1})
        await asyncio.to_thread(request)

    async def test_a_worker_that_returns_after_final_ends_the_session_cleanly(self):
        """2026-12-15: polyasr returned from its handler after `final` without a close
        frame. The facade read that as ConnectionClosedError and refused a session it
        had just served: an error frame, close 1013, and the router logging the
        dictation as 503 "Harmony inference unavailable: ConnectionClosedError"."""
        script=Path(self.cfg['argv'][1])
        script.write_text("""
import json,sys
from fastapi import FastAPI,WebSocket
import uvicorn
app=FastAPI();resident=[]
@app.get('/livestack/residence')
def residence():return {'units':[{'kind':'asr','resident':'asr'in resident}]}
@app.post('/livestack/model/warm')
def warm():resident.append('asr');return {'resident':resident}
@app.post('/livestack/model/evict')
def evict():resident.clear();return {'resident':resident}
@app.websocket('/ws/transcribe')
async def ws(w:WebSocket):
 await w.accept();await w.receive_json();await w.send_json({'type':'started'})
 while True:
  message=await w.receive()
  if message['type']=='websocket.disconnect':return
  if message.get('text') and json.loads(message['text'])['type']=='stop':
   await w.send_json({'type':'final','text':'served'});return
uvicorn.run(app,host='127.0.0.1',port=int(sys.argv[1]),log_level='error')
""")
        async def admit(unit):
            await self.node.warm(unit)
            return {'granted':True,'device_id':self.cfg['device_id']}
        self.node.admit=admit
        def request():
            with SessionClient(create_app(self.node))as c:
                with c.websocket_connect('/ws/transcribe')as ws:
                    ws.send_json({'type':'start','protocol':1,'sessionId':'clean-end'})
                    m=ws.receive_json()
                    while m['type']=='warming':m=ws.receive_json()
                    self.assertEqual(m['type'],'started')
                    ws.send_json({'type':'stop'})
                    m=ws.receive_json()
                    while m['type']=='warming':m=ws.receive_json()
                    self.assertEqual(m,{'type':'final','text':'served'})
                    after=ws.receive()
                    self.assertEqual(after['type'],'websocket.close',after)
                    self.assertNotEqual(after.get('code'),1013,after)
        await asyncio.to_thread(request)

    async def test_audio_sent_during_a_cold_admission_is_acked_held_and_replayed(self):
        """2026-11-17 14:05 CST via hto-histo-na: the door said `started`, then
        stopped reading while node-d cold-loaded for 12 s. The client's unacked
        window filled at 25 chunks and most of the utterance never left the phone.
        The door must keep accepting what it said it would: ack each frame into the
        resume cache, hold `stop`, and replay both once the worker attaches."""
        script=Path(self.cfg['argv'][1])
        script.write_text("""
import json,sys
from fastapi import FastAPI,WebSocket
import uvicorn
app=FastAPI();resident=[]
@app.get('/livestack/residence')
def residence():return {'units':[{'kind':'asr','resident':'asr'in resident}]}
@app.post('/livestack/model/warm')
def warm():resident.append('asr');return {'resident':resident}
@app.post('/livestack/model/evict')
def evict():resident.clear();return {'resident':resident}
@app.websocket('/ws/transcribe')
async def ws(w:WebSocket):
 await w.accept();setup=await w.receive_json();await w.send_json({'type':'started'})
 frames={}
 try:
  while True:
   message=await w.receive()
   if message['type']=='websocket.disconnect':return
   if message.get('bytes'):
    frame=message['bytes'];frames[int.from_bytes(frame[8:16],'big')]=frame
   elif json.loads(message['text'])['type']=='stop':
    await w.send_json({'type':'final','text':'ok','frames':len(frames),'last':max(frames)});return
 except Exception:pass
uvicorn.run(app,host='127.0.0.1',port=int(sys.argv[1]),log_level='error')
""")
        attached={}
        async def admit(unit):
            await asyncio.sleep(1.0)          # a cold load: the person is already talking
            await self.node.warm(unit)
            attached['at']=__import__('time').monotonic()
            return {'granted':True,'device_id':self.cfg['device_id']}
        self.node.admit=admit
        def frame(seq):return b'BASR'+bytes([1,1,0,0])+seq.to_bytes(8,'big')+b'audio'
        got={'acks':[],'final':None,'ack_times':[]}
        def request():
            import time as _t
            with SessionClient(create_app(self.node)) as c:
                with c.websocket_connect('/ws/transcribe') as ws:
                    ws.send_json({'type':'start','protocol':1,'sessionId':'cold','control':2})
                    self.assertEqual(ws.receive_json()['type'],'started')
                    for seq in range(30):ws.send_bytes(frame(seq))
                    ws.send_json({'type':'stop','stopId':'s1'})
                    while True:
                        m=ws.receive_json()
                        if m['type']=='ack':got['acks'].append(m['ackSeq']);got['ack_times'].append(_t.monotonic())
                        elif m['type']=='final':got['final']=m;return
        await asyncio.to_thread(request)
        self.assertEqual(got['final'],{'type':'final','text':'ok','frames':30,'last':29},
                         'every frame sent during the load reached the worker, then the stop')
        self.assertEqual(max(got['acks']),29)
        self.assertEqual(got['acks'],sorted(got['acks']),'acks only move forward')
        self.assertLess(got['ack_times'][0],attached['at'],'acks arrive while the worker is still loading')
        self.assertEqual(self.node.active,0)

    async def test_a_disconnect_during_a_cold_admission_releases_the_grant(self):
        async def admit(unit):
            await asyncio.sleep(.8)
            await self.node.warm(unit)
            return {'granted':True,'device_id':self.cfg['device_id']}
        self.node.admit=admit
        frame=b'BASR'+bytes([1,1,0,0])+(0).to_bytes(8,'big')+b'audio'
        def request():
            with SessionClient(create_app(self.node)) as c:
                with c.websocket_connect('/ws/transcribe') as ws:
                    ws.send_json({'type':'start','protocol':1,'sessionId':'gone'})
                    ws.receive_json()
                    ws.send_bytes(frame)
                    self.assertEqual(ws.receive_json()['ackSeq'],0)
                    # Leaving the session sends a disconnect during admission.
        await asyncio.to_thread(request)
        await asyncio.sleep(1.2)
        self.assertEqual(self.node.active,0,'a socket that left during the load must not pin the device')

    # --- warm admission: the load overlaps with the person starting to speak ---

    async def test_admission_starts_at_session_start_and_reports_warming(self):
        async def admit(unit):
            await asyncio.sleep(.6)
            await self.node.warm(unit)
            return {'granted':True,'device_id':self.cfg['device_id']}
        self.node.admit=admit
        self.node.config['warm_expected_s']=20
        seen=[]
        def request():
            with SessionClient(create_app(self.node)) as c:
                with c.websocket_connect('/ws/transcribe') as ws:
                    ws.send_json({'type':'start','protocol':1,'sessionId':'warm-session'})
                    seen.append(ws.receive_json())
                    # No audio has been sent: admission already runs, and the
                    # client is told so instead of waiting in silence.
                    seen.append(ws.receive_json())
        await asyncio.to_thread(request)
        self.assertEqual(seen[0]['type'],'started')
        self.assertEqual(seen[1]['type'],'warming')
        self.assertEqual(seen[1]['expectedMs'],20000)
        self.assertEqual(seen[1]['sessionId'],'warm-session')
        self.assertGreaterEqual(seen[1]['elapsedMs'],200)

    async def test_refused_admission_says_why_in_frame_and_close(self):
        async def admit(_unit):return {'granted':False}
        self.node.admit=admit
        from starlette.websockets import WebSocketDisconnect
        got={}
        def request():
            with SessionClient(create_app(self.node)) as c:
                with c.websocket_connect('/ws/transcribe') as ws:
                    ws.send_json({'type':'start','protocol':1,'sessionId':'refused'})
                    ws.receive_json()
                    got['frame']=ws.receive_json()
                    try:ws.receive_json()
                    except WebSocketDisconnect as exc:got['close']=(exc.code,exc.reason)
        await asyncio.to_thread(request)
        self.assertEqual(got['frame']['type'],'error')
        self.assertTrue(got['frame']['error'].startswith('Harmony did not grant this device (request '))
        self.assertEqual(got['close'][0],1013)
        self.assertTrue(got['close'][1].startswith('Harmony did not grant this device (request '))
        self.assertEqual(self.node.active,0)

    async def test_disconnect_before_audio_releases_the_grant(self):
        async def admit(unit):
            await self.node.warm(unit)
            return {'granted':True,'device_id':self.cfg['device_id']}
        self.node.admit=admit
        def request():
            with SessionClient(create_app(self.node)) as c:
                with c.websocket_connect('/ws/transcribe') as ws:
                    ws.send_json({'type':'start','protocol':1,'sessionId':'abandoned'})
                    ws.receive_json()
                    import time as _t;_t.sleep(1.5)
        await asyncio.to_thread(request)
        await asyncio.sleep(.2)
        self.assertEqual(self.node.active,0,'a socket that never sent audio must not pin the device')

    # --- adaptive keep-warm ---------------------------------------------------

    async def test_default_idle_policy_is_unchanged(self):
        await self.node.warm('asr')
        self.node.last_served=__import__('time').monotonic()
        self.node.last_used-=2
        await self.node.sweep()
        self.assertIsNone(self.node.process,'keep_warm_after_use_s defaults to off')

    async def test_a_served_worker_stays_warm_longer_but_a_speculative_one_does_not(self):
        self.node.config.update(keep_warm_after_use_s=30,keep_warm_max_s=900)
        await self.node.warm('asr')            # speculative: nothing served
        self.node.last_used-=2
        await self.node.sweep()
        self.assertIsNone(self.node.process,'a never-used warm is released at the floor')
        await self.node.warm('asr')
        self.node.last_served=__import__('time').monotonic()   # a real session ended
        self.node.last_used-=2
        await self.node.sweep()
        self.assertIsNotNone(self.node.process,'a worker that just served stays warm')
        self.node.last_used-=40
        await self.node.sweep()
        self.assertIsNone(self.node.process,'and is still released after the window')

    async def test_unset_keep_warm_adapts_to_how_soon_users_come_back(self):
        self.node.config.update(idle_seconds=60,keep_warm_max_s=900)
        self.node.last_served=__import__('time').monotonic()
        self.assertEqual(self.node.keep_warm_window(),60,'no history: the floor')
        self.node.use_gaps.extend([150,200,240,400])      # dictations minutes apart
        self.assertEqual(self.node.keep_warm_window(),400,'p75 of the returns')
        self.node.use_gaps.clear(); self.node.use_gaps.extend([1800,3600,7200])
        self.assertEqual(self.node.keep_warm_window(),60,'a sparse pattern keeps the floor')
        self.node.use_gaps.clear(); self.node.use_gaps.extend([150,200,240])
        self.node.config.update(keep_warm_after_use_s=0)
        self.assertEqual(self.node.keep_warm_window(),60,'0 turns it off')

    async def test_served_sessions_record_the_gaps_between_them(self):
        for i in range(3):
            self.node.holds[f't{i}']=object()
            self.node.finish(f't{i}')
        self.node.holds['poll']=object()
        self.node.finish('poll',used=False)                 # a read is not a return
        self.assertEqual(len(self.node.use_gaps),2)

    async def test_keep_warm_is_capped_and_never_below_the_floor(self):
        self.node.config.update(keep_warm_after_use_s=10**6,keep_warm_max_s=120)
        self.node.last_served=1.0
        self.assertEqual(self.node.keep_warm_window(),120)
        self.node.config.update(keep_warm_after_use_s=5,idle_seconds=60)
        self.assertEqual(self.node.keep_warm_window(),60)

    async def test_planner_eviction_ignores_the_keep_warm_window(self):
        self.node.config.update(keep_warm_after_use_s=600)
        await self.node.warm('asr')
        self.node.last_served=__import__('time').monotonic()
        await self.node.evict('asr')
        self.assertIsNone(self.node.process,'keep-warm is not a pin')



class UnitsProbeTest(unittest.TestCase):
    """node-g / node-h 2026-11-23: the node announced polytts engines whose model files were
    absent (its `units` list is hand-kept), and the broker evicted live work to warm them."""

    def cfg(self, code, **extra):
        return dict(units=[{'kind':'voxcpm','footprint':{'vram_bytes':6}},
                           {'kind':'dots','footprint':{'vram_bytes':7}}],
                    default_unit='voxcpm', units_probe=[sys.executable, '-c', code], **{'env':{}, **extra})

    def probe(self, cfg):
        from livestack_node.process_node import probe_units
        with self.assertLogs('livestack.process_node', 'WARNING') as logs:
            return probe_units(cfg), '\n'.join(logs.output)

    def test_a_declared_unit_the_probe_does_not_name_is_dropped_with_its_reason(self):
        out, logs = self.probe(self.cfg(
            "import sys;print('dots model missing',file=sys.stderr);print('[\"voxcpm\",\"qwen\"]')"))
        self.assertEqual(out['units'], [{'kind':'voxcpm','footprint':{'vram_bytes':6}}])
        self.assertEqual(out['default_unit'], 'voxcpm')
        self.assertIn('unit dots not offered', logs)
        self.assertIn('dots model missing', logs)
        self.assertEqual(ProcessNode(dict(out, worker_port=1)).rows.keys(), {'voxcpm'})

    def test_a_dropped_default_falls_to_the_first_surviving_row(self):
        out, logs = self.probe(self.cfg("print('[\"dots\"]')"))
        self.assertEqual([r['kind'] for r in out['units']], ['dots'])
        self.assertEqual(out['default_unit'], 'dots')
        self.assertIn('default_unit voxcpm dropped', logs)

    def test_a_failed_timed_out_or_unreadable_probe_keeps_the_declared_units(self):
        from livestack_node import process_node
        for code in ["raise SystemExit(3)", "print('voxcpm')", "print('[1]')",
                     "import time;time.sleep(5)"]:
            with self.subTest(code=code), unittest.mock.patch.object(process_node, 'UNITS_PROBE_TIMEOUT_S', 1):
                cfg = self.cfg(code)
                out, logs = self.probe(cfg)
                self.assertEqual(out, cfg)
                self.assertIn('keeping the declared units', logs)
        cfg = dict(self.cfg(''), units_probe=['/nonexistent/probe'])
        self.assertEqual(self.probe(cfg)[0], cfg)

    def test_a_probe_that_prints_rows_gives_the_declared_units_their_attributes(self):
        """polytts `engines.py --declare` / polyasr `harmony_units.py`: the provider says what
        its units are, so the fleet catalog sees speech units (2026-12-03: it saw none)."""
        out, logs = self.probe(self.cfg(
            "import json;print(json.dumps([{'kind':'voxcpm','attributes':{'class':'speech','task':'tts'}}]))",
        ))
        self.assertEqual(out['units'], [{'kind':'voxcpm','footprint':{'vram_bytes':6},
                                         'attributes':{'class':'speech','task':'tts'}}])
        self.assertIn('unit dots not offered', logs)
        cfg = self.cfg("import json;print(json.dumps([{'kind':'voxcpm','attributes':{'class':'speech'}}]))")
        cfg['units'][0]['attributes'] = {'class': 'operator'}          # the config's own keys win
        self.assertEqual(self.probe(cfg)[0]['units'][0]['attributes'], {'class': 'operator'})

    def test_a_unit_the_provider_declares_in_full_is_offered_without_a_config_row(self):
        out, logs = self.probe(self.cfg(
            "import json;print(json.dumps([{'kind':'voxcpm','attributes':{'class':'speech'}},"
            "{'kind':'qwen','attributes':{'class':'speech'},'footprint':{'vram_bytes':9}}]))"))
        self.assertEqual([r['kind'] for r in out['units']], ['voxcpm', 'qwen'])
        self.assertEqual(out['units'][1]['footprint'], {'vram_bytes': 9})
        self.assertIn('unit qwen offered', logs)

    def test_a_probe_that_fails_once_is_tried_again(self):
        """xc-mac-studio 2026-12-03: the probe died at start-up with EINTR once."""
        import tempfile
        from livestack_node import process_node
        with tempfile.TemporaryDirectory() as d, \
                unittest.mock.patch.object(process_node, 'UNITS_PROBE_RETRY_S', 0):
            mark = Path(d) / 'tried'
            code = (f"import pathlib,sys;p=pathlib.Path({str(mark)!r})\n"
                    "if not p.exists(): p.touch(); sys.exit(1)\n"
                    "print('[\"voxcpm\"]')")
            out, logs = self.probe(self.cfg(code))
        self.assertEqual([r['kind'] for r in out['units']], ['voxcpm'])
        self.assertIn('trying again', logs)

    def test_an_interpreter_interrupted_at_start_up_is_tried_longer(self):
        """xc-mac-studio 2026-12-03: EINTR outlasted three quick tries; it gets six."""
        import tempfile
        from livestack_node import process_node
        with tempfile.TemporaryDirectory() as d, \
                unittest.mock.patch.object(process_node, 'UNITS_PROBE_RETRY_S', 0):
            count = Path(d) / 'n'
            code = (f"import pathlib,sys;p=pathlib.Path({str(count)!r})\n"
                    "n=int(p.read_text()) if p.exists() else 0;p.write_text(str(n+1))\n"
                    "if n<4: sys.stderr.write('InterruptedError: [Errno 4] Interrupted system call');sys.exit(1)\n"
                    "print('[\"voxcpm\"]')")
            out, logs = self.probe(self.cfg(code))
            self.assertEqual(count.read_text(), '5')
        self.assertEqual([r['kind'] for r in out['units']], ['voxcpm'])

    def test_a_probe_that_leaves_no_unit_refuses_to_start(self):
        from livestack_node.process_node import probe_units
        with self.assertRaises(RuntimeError), self.assertLogs('livestack.process_node', 'WARNING'):
            probe_units(self.cfg("print('[]')"))

    def test_no_probe_changes_nothing(self):
        from livestack_node.process_node import probe_units
        cfg = self.cfg('')
        del cfg['units_probe']
        self.assertIs(probe_units(cfg), cfg)

    def test_the_probe_runs_with_the_workers_env_and_cwd(self):
        with tempfile.TemporaryDirectory() as d:
            code = ("import json,os;print(json.dumps([os.environ['PROBE_KIND']] if "
                    "os.getcwd()==os.path.realpath(%r) else []))" % d)
            out, _logs = self.probe(self.cfg(code, cwd=d, env={'PROBE_KIND':'dots'}))
        self.assertEqual([r['kind'] for r in out['units']], ['dots'])


if __name__ == '__main__': unittest.main()
