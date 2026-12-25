"""A node that starts its worker on whichever of its cards the plan names."""
import json
import socket
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException

from livestack_node.process_node import ProcessNode, gpu_inventory

WORKER = r'''
import json,os,sys
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
open(sys.argv[2],'a').write(json.dumps({k:os.environ.get(k) for k in
  ('CUDA_VISIBLE_DEVICES','LIVESTACK_DEVICE_ID','LIVESTACK_DEVICE_IDS','LIVESTACK_DEVICE_BUDGETS')})+'\n')
resident=[]
class H(BaseHTTPRequestHandler):
 def log_message(self,*a): pass
 def do_GET(self):
  body={'units':[{'kind':'flux','resident':'flux' in resident}]}
  self.send_response(200);self.end_headers();self.wfile.write(json.dumps(body).encode())
 def do_POST(self):
  data=json.loads(self.rfile.read(int(self.headers.get('Content-Length','0'))) or b'{}')
  if self.path.endswith('/warm'): resident.append(data['unit'])
  elif self.path.endswith('/evict'): resident.clear()
  self.send_response(200);self.end_headers();self.wfile.write(json.dumps({'resident':resident}).encode())
ThreadingHTTPServer(('127.0.0.1',int(sys.argv[1])),H).serve_forever()
'''

CARDS = [{'id': 'h/aaaa', 'uuid': 'GPU-a'}, {'id': 'h/bbbb', 'uuid': 'GPU-b'},
         {'id': 'h/cccc', 'uuid': 'GPU-c'}]


class CardsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        script = Path(self.temp.name) / 'worker.py'
        script.write_text(WORKER)
        self.starts = Path(self.temp.name) / 'starts.jsonl'
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            port = s.getsockname()[1]
        self.cfg = dict(host_id='h', node_id='h:1', kind='imagegen', port=0, worker_port=port,
                        argv=[sys.executable, str(script), str(port), str(self.starts)], env={},
                        device_candidates=CARDS,
                        units=[{'kind': 'flux', 'footprint': {'vram_bytes': 36}, 'max_devices': 2}],
                        default_unit='flux', idle_seconds=30, start_timeout=5, stop_timeout=2,
                        verify_loopback=False)
        self.node = ProcessNode(self.cfg)
        self.addAsyncCleanup(self.node.close)

    def started(self):
        return [json.loads(r) for r in self.starts.read_text().splitlines()]

    async def test_the_worker_starts_on_exactly_the_planned_cards_primary_first(self):
        await self.node.warm('flux', devices=['h/cccc', 'h/aaaa'],
                             budgets={'h/cccc': {'vram_bytes': 20}, 'h/aaaa': {'vram_bytes': 22}},
                             shares={'h/cccc': {'vram_bytes': 18}, 'h/aaaa': {'vram_bytes': 18}})
        [env] = self.started()
        self.assertEqual(env['CUDA_VISIBLE_DEVICES'], 'GPU-c,GPU-a')
        self.assertEqual(env['LIVESTACK_DEVICE_ID'], 'h/cccc')
        self.assertEqual(json.loads(env['LIVESTACK_DEVICE_IDS']), ['h/cccc', 'h/aaaa'])
        self.assertEqual(json.loads(env['LIVESTACK_DEVICE_BUDGETS'])['h/aaaa'], {'vram_bytes': 22})

    async def test_residence_reports_the_copy_on_every_card_with_its_share(self):
        await self.node.warm('flux', devices=['h/bbbb', 'h/aaaa'],
                             shares={'h/bbbb': {'vram_bytes': 20}, 'h/aaaa': {'vram_bytes': 16}})
        r = await self.node.residence()
        self.assertEqual(r['device_id'], 'h/bbbb')
        self.assertEqual(r['device_candidates'][0], 'h/bbbb')
        self.assertEqual(sorted(r['device_candidates']), ['h/aaaa', 'h/bbbb', 'h/cccc'])
        [row] = r['units']
        self.assertEqual(row['devices'], ['h/bbbb', 'h/aaaa'])
        self.assertEqual(row['shares']['h/aaaa'], {'vram_bytes': 16})

    async def test_a_warm_on_other_cards_restarts_an_idle_worker_there(self):
        await self.node.warm('flux', devices=['h/aaaa', 'h/bbbb'])
        await self.node.warm('flux', devices=['h/bbbb', 'h/cccc'])
        self.assertEqual([e['CUDA_VISIBLE_DEVICES'] for e in self.started()],
                         ['GPU-a,GPU-b', 'GPU-b,GPU-c'])

    async def test_a_card_the_node_does_not_have_is_refused(self):
        with self.assertRaises(HTTPException) as e:
            await self.node.warm('flux', devices=['h/aaaa', 'elsewhere/zzzz'])
        self.assertEqual(e.exception.status_code, 409)
        self.assertIsNone(self.node.process)

    def test_pinning_cards_in_config_beside_candidates_is_refused(self):
        with self.assertRaises(ValueError):
            ProcessNode(dict(self.cfg, env={'CUDA_VISIBLE_DEVICES': '1'}))


def test_inventory_ids_match_the_id_a_pinned_worker_reports(monkeypatch):
    import subprocess

    class Done:
        stdout = 'GPU-ad09a6ed-53fa-ab11-be9a-1ef205b05b97, 24576, 8160\n'
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: Done())
    [card] = gpu_inventory('xc-tower-ubuntu')
    assert card['id'] == 'xc-tower-ubuntu/a46c4c2e'     # what Harmony reports for that card today
    assert card['free'] == {'vram_bytes': 8160 * 1048576}
