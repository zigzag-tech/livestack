"""Download pinned snapshots and record file hashes without loading a model.

Run with the control environment, not a modality's Transformers environment.
The output is preparation evidence only; it never enables a worker or membership.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys


def inventory(snapshot, require_weights=True):
    records = []
    for path in sorted(Path(snapshot).rglob('*'), key=lambda item: item.relative_to(snapshot).as_posix()):
        if not path.is_file():
            continue
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for chunk in iter(lambda: stream.read(8*1024**2), b''):
                digest.update(chunk)
        records.append({'path': path.relative_to(snapshot).as_posix(),
                        'bytes': path.stat().st_size, 'sha256': digest.hexdigest()})
    if not records or require_weights and not any(record['path'].endswith(('.safetensors', '.bin', '.pt')) for record in records):
        raise ValueError('snapshot has no model weights')
    return records


def main():
    from huggingface_hub import HfApi, snapshot_download
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', required=True)
    parser.add_argument('--models', required=True)
    parser.add_argument('--proxy')
    parser.add_argument('--log')
    args = parser.parse_args()
    if args.log:
        sys.stdout = open(args.log, 'a', encoding='utf-8', buffering=1)
        sys.stderr = sys.stdout
    if args.proxy:
        os.environ.update(HTTP_PROXY=args.proxy, HTTPS_PROXY=args.proxy)
    root = Path(args.root)
    root.mkdir(parents=True, exist_ok=True)
    specs = json.loads(Path(args.models).read_text(encoding='utf-8-sig'))
    results = {}
    for spec in specs:
        name = spec['name']
        try:
            revision = spec.get('revision')
            # Pin a resolved revision before downloading, including on retries.
            pin = root/(name+'-pin.json')
            if pin.exists():
                previous = json.loads(pin.read_text())
                if previous['repo'] != spec['repo']:
                    raise ValueError('staged model name already binds another repository')
                if spec.get('revision') and previous['revision'] != spec['revision']:
                    raise ValueError('staged model pin differs from the explicitly requested revision')
                revision = previous['revision']
            else:
                if not revision:
                    revision = HfApi().model_info(spec['repo']).sha
                pin.write_text(json.dumps({'repo': spec['repo'], 'revision': revision}, indent=2))
            print(json.dumps({'model': name, 'state': 'downloading', 'revision': revision}), flush=True)
            seed = root/'seeds'/name/revision
            require_weights = spec.get('require_weights', True)
            if seed.is_dir():
                expected = json.loads((root/'seeds'/'source-manifest.json').read_text())[name]
                files = inventory(seed, require_weights)
                if expected['revision'] != revision or files != expected['files']:
                    raise ValueError('LAN seed does not match the source file hashes')
                snapshot = str(seed)
            else:
                snapshot = snapshot_download(repo_id=spec['repo'], revision=revision,
                                             cache_dir=str(root/'hub'), max_workers=2)
                files = inventory(snapshot, require_weights)
            # A separate runtime cache exposes complete snapshots only. Existing
            # partial downloads are retained in hub/ for safe download resumption.
            cache = root/'runtime-hub'/('models--'+spec['repo'].replace('/', '--'))
            selected = cache/'snapshots'/revision
            selected.parent.mkdir(parents=True, exist_ok=True)
            if not selected.exists():
                selected.symlink_to(Path(snapshot).resolve(), target_is_directory=True)
            (cache/'refs').mkdir(exist_ok=True)
            (cache/'refs'/'main').write_text(revision)
            if spec.get('local_directory'):
                local = root/spec['local_directory']
                local.parent.mkdir(parents=True, exist_ok=True)
                if local.exists() and local.resolve() != Path(snapshot).resolve():
                    raise ValueError('local model alias already binds another snapshot')
                if not local.exists():
                    local.symlink_to(Path(snapshot).resolve(), target_is_directory=True)
            result = {'state': 'staged', 'qualified': False, 'repo': spec['repo'],
                      'revision': revision, 'snapshot': snapshot,
                      'runtime_snapshot': str(selected), 'files': files}
        except Exception as error:
            result = {'state': 'preparation-error', 'qualified': False,
                      'repo': spec['repo'], 'error': f'{type(error).__name__}: {error}'}
        results[name] = result
        receipt = root/(name+'-receipt.json')
        receipt.write_text(json.dumps(result, indent=2), encoding='utf-8')
        temporary = root/'models.tmp'
        temporary.write_text(json.dumps(results, indent=2), encoding='utf-8')
        temporary.replace(root/'models.json')
        print(json.dumps({'model': name, 'state': result['state']}), flush=True)
    if any(result['state'] != 'staged' for result in results.values()):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
