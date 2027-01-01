"""RTX installation smoke check. This grants no inference or fleet qualification."""
import gc
import json
import time


def main():
    from livestack_node.windows_inference import probe_runtime
    result = probe_runtime()
    result['scope'] = 'cuda-hardware-smoke-only'
    if result['state'] != 'software-ready':
        print(json.dumps(result))
        raise SystemExit(2)
    import torch
    if result['cuda'].get('uuid') in (None, '', 'unknown'):
        raise RuntimeError('A real device UUID is required; do not invent a host/gpu0 identity')
    started = time.monotonic()
    samples = []
    for _ in range(3):
        value = torch.arange(64, dtype=torch.float32, device='cuda').repeat(64, 1)
        identity = torch.eye(64, device='cuda')
        output = value @ identity
        torch.cuda.synchronize()
        assert torch.equal(value, output)
        samples.append({'allocated_bytes': torch.cuda.memory_allocated(),
                        'reserved_bytes': torch.cuda.memory_reserved()})
        del value, identity, output
        gc.collect()
        torch.cuda.empty_cache()
        torch.cuda.synchronize()
    result.update(state='hardware-smoke-passed', samples=samples,
                  elapsed_seconds=round(time.monotonic()-started, 3),
                  inference_qualified=False, fleet_activation=False)
    print(json.dumps(result))


if __name__ == '__main__':
    main()
