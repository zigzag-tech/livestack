"""Bind a source-pinned CPU provider facade to local warm/exclusive fencing."""
import argparse
import hashlib
import importlib.util
from pathlib import Path
import sys

import httpx
from fastapi import HTTPException

if __package__:
    from .warm_gate import gate, WarmBusyError
else:
    # The provider runs this file directly so its existing framework_root keeps
    # selecting its own node kit, rather than inheriting the training backport.
    _spec = importlib.util.spec_from_file_location('_provider_warm_gate', Path(__file__).with_name('warm_gate.py'))
    _guard = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_guard)
    gate, WarmBusyError = _guard.gate, _guard.WarmBusyError


def install(module):
    original = module.ProcessNode.warm

    async def warm(node, unit, headers=None, budget=None, *args, **kwargs):
        try:
            # Held through CPU initialization and native warm, not just GPU allocation.
            # The exclusive runner holds the opposite lock through drain and child exit.
            with gate(node.config['device_id']):
                auth = {}
                if node.config.get('broker_token_file'):
                    auth['Authorization'] = 'Bearer ' + Path(node.config['broker_token_file']).read_text().strip()
                response = await node.http.get(node.config['broker_url'].rstrip('/') + '/status',
                    headers=auth, timeout=5)
                response.raise_for_status()
                leases = response.json().get('device_leases')
                if not isinstance(leases, list) or any(not isinstance(row, dict) or
                        not isinstance(row.get('device_id'), str) for row in leases):
                    raise ValueError('authoritative local device lease state required')
                if any(row['device_id'] == node.config['device_id'] for row in leases):
                    raise HTTPException(409, 'local device lease defers provider model startup')
                return await original(node, unit, headers, budget, *args, **kwargs)
        except WarmBusyError:
            raise HTTPException(409, 'exclusive work defers provider model startup') from None
        except (httpx.HTTPError, ValueError, OSError):
            raise HTTPException(503, 'local model startup authority unavailable') from None

    module.ProcessNode.warm = warm


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime', type=Path, required=True)
    parser.add_argument('--runtime-sha256', required=True)
    parser.add_argument('config', type=Path)
    args = parser.parse_args()
    if hashlib.sha256(args.runtime.read_bytes()).hexdigest() != args.runtime_sha256:
        raise ValueError('source-pinned existing provider runtime required')
    spec = importlib.util.spec_from_file_location('_harmony_pinned_process_node', args.runtime)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    install(module)
    sys.argv = [str(args.runtime), str(args.config)]
    module.main()


if __name__ == '__main__':
    main()
