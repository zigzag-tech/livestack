import asyncio
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException
from livestack_node import fenced_exclusive_run as runner
from livestack_node import process_node_warm_fence as entry
from livestack_node.warm_gate import gate, WarmBusyError


class WarmGateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.environment = patch.dict(os.environ, HARMONY_WARM_FENCE_DIR=self.temporary.name)
        self.environment.start()
        self.original = AsyncMock(return_value={'resident': ['drama3_unconditioned']})
        self.module = SimpleNamespace(ProcessNode=type('Node', (), {'warm': self.original}))
        entry.install(self.module)
        self.node = self.module.ProcessNode()
        self.node.config = dict(device_id='zz-tower0/2aef6b61', broker_url='http://authority')
        self.node.http = SimpleNamespace(get=AsyncMock(return_value=self.response([])))

    def tearDown(self):
        self.environment.stop()
        self.temporary.cleanup()

    def response(self, leases):
        return httpx.Response(200, json={'device_leases': leases},
            request=httpx.Request('GET', 'http://authority/status'))

    async def test_lease_and_drain_both_refuse_before_original_model_warm(self):
        for state in ('draining', 'exclusive', 'expired_draining'):
            self.node.http.get.return_value = self.response([dict(device_id='zz-tower0/2aef6b61', state=state)])
            with self.assertRaises(HTTPException) as caught:
                await self.node.warm('drama3_unconditioned')
            self.assertEqual(caught.exception.status_code, 409)
        self.original.assert_not_awaited()

    async def test_other_device_does_not_block_original_call_or_change_arguments(self):
        self.node.http.get.return_value = self.response([dict(device_id='other/card', state='exclusive')])
        headers, budget = {'caller': 'second'}, {'vram_bytes': 123}
        result = await self.node.warm('drama3_unconditioned', headers, budget)
        self.assertEqual(result, {'resident': ['drama3_unconditioned']})
        self.original.assert_awaited_once_with(self.node, 'drama3_unconditioned', headers, budget)

    async def test_authority_failure_and_missing_lease_state_fail_closed(self):
        for response in (httpx.Response(503, request=httpx.Request('GET', 'http://authority/status')),
                         httpx.Response(200, json={}, request=httpx.Request('GET', 'http://authority/status'))):
            self.node.http.get.return_value = response
            with self.assertRaises(HTTPException) as caught:
                await self.node.warm('drama3_unconditioned')
            self.assertEqual(caught.exception.status_code, 503)
        self.original.assert_not_awaited()

    async def test_exclusive_fence_refuses_before_authority_or_worker_initialization(self):
        with gate('zz-tower0/2aef6b61', exclusive=True):
            with self.assertRaises(HTTPException) as caught:
                await self.node.warm('drama3_unconditioned')
            self.assertEqual(caught.exception.status_code, 409)
        self.node.http.get.assert_not_awaited()
        self.original.assert_not_awaited()

    async def test_warm_holds_shared_fence_until_original_operation_finishes(self):
        entered, finish = asyncio.Event(), asyncio.Event()
        async def loading(*args):
            entered.set()
            await finish.wait()
            return {'resident': ['drama3_unconditioned']}
        self.original.side_effect = loading
        task = asyncio.create_task(self.node.warm('drama3_unconditioned'))
        await entered.wait()
        try:
            with self.assertRaises(WarmBusyError):
                with gate('zz-tower0/2aef6b61', exclusive=True):
                    pass
        finally:
            finish.set()
            await task
        with gate('zz-tower0/2aef6b61', exclusive=True):
            pass

    async def test_other_process_cannot_acquire_exclusive_during_warm(self):
        code = "from livestack_node.warm_gate import gate, WarmBusyError\ntry:\n with gate('zz-tower0/2aef6b61', exclusive=True): pass\nexcept WarmBusyError: raise SystemExit(12)"
        with gate('zz-tower0/2aef6b61'):
            result = subprocess.run([sys.executable, '-c', code], capture_output=True, env=os.environ)
        self.assertEqual(result.returncode, 12, result.stderr.decode())
        result = subprocess.run([sys.executable, '-c', code], capture_output=True, env=os.environ)
        self.assertEqual(result.returncode, 0, result.stderr.decode())

    async def test_runner_holds_fence_through_existing_supervisor_cleanup(self):
        def supervised(*args, **kwargs):
            with self.assertRaises(WarmBusyError):
                with gate('zz-tower0/2aef6b61'):
                    pass
            return 7
        with patch.object(runner, 'original_run', side_effect=supervised) as original:
            self.assertEqual(runner.run(['command'], device_id='zz-tower0/2aef6b61', wait_seconds=0), 7)
        original.assert_called_once_with(['command'], device_id='zz-tower0/2aef6b61', wait_seconds=0)
        with gate('zz-tower0/2aef6b61'):
            pass

    async def test_actual_installed_provider_refuses_before_starting_model(self):
        # Local integration with the exact runtime involved in the host OOM.
        runtime = Path('/home/ubuntu/.local/share/harmony-process-node/releases/admit-wait/process_node.py')
        if not runtime.exists():
            self.skipTest('host-specific installed runtime unavailable')
        spec = importlib.util.spec_from_file_location('_warm_gate_actual_runtime_test', runtime)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        config = dict(device_id='zz-tower0/2aef6b61', broker_url='http://authority',
            units=[dict(kind='drama3_unconditioned')], default_unit='drama3_unconditioned', worker_port=28227)
        node = module.ProcessNode(config)
        await node.http.aclose()
        node.http = SimpleNamespace(get=AsyncMock(return_value=self.response([
            dict(device_id=config['device_id'], state='exclusive')])) )
        node._start = AsyncMock()
        entry.install(module)
        with self.assertRaises(HTTPException) as caught:
            await node.warm('drama3_unconditioned')
        self.assertEqual(caught.exception.status_code, 409)
        node._start.assert_not_awaited()
        node.http.get.return_value = self.response([])
        node._refresh = AsyncMock()
        node._request = AsyncMock(return_value={'resident': ['drama3_unconditioned']})
        result = await node.warm('drama3_unconditioned')
        self.assertEqual(result['resident'], ['drama3_unconditioned'])
        node._start.assert_awaited_once()

    async def test_standalone_provider_does_not_preload_another_node_kit(self):
        code = "import runpy,sys\nrunpy.run_path(sys.argv[1])\nassert 'livestack_node' not in sys.modules\nassert 'torch' not in sys.modules"
        result = subprocess.run([sys.executable, '-c', code, entry.__file__],
            capture_output=True, env=os.environ)
        self.assertEqual(result.returncode, 0, result.stderr.decode())


if __name__ == '__main__':
    unittest.main()
