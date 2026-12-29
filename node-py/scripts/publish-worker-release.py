#!/usr/bin/env python3
"""Build (optionally) and publish a Livestack worker release bundle as the authority's desired release.

Examples (see node-py/docs/worker-self-update.md):

  # Build from a git commit into a release source dir, then publish into a LOCAL authority state dir:
  node-py/scripts/publish-worker-release.py --commit origin/main \
      --out-root ~/.local/share/livestack-workload-releases \
      --state-dir /path/to/authority-state-dir

  # Publish an already built release directory over HTTP(S) with an admin token (token never on argv):
  LIVESTACK_ADMIN_TOKEN=... node-py/scripts/publish-worker-release.py \
      --release-dir ~/.local/share/livestack-workload-releases/livestack-<sha8> \
      --authority http://authority:8802

  # Print the authority's release public key hex for pinning into worker configs:
  node-py/scripts/publish-worker-release.py --state-dir /path/to/authority-state-dir --show-pubkey
"""
import argparse
import json
from pathlib import Path
import subprocess
import sys

NODE_PY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(NODE_PY))

from livestack_node.workloads import worker_releases


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--release-dir', help='already built livestack-<sha8> release directory')
    parser.add_argument('--commit', help='git commit/ref to build first with build-worker-release.py')
    parser.add_argument('--out-root', default=str(Path.home() / '.local/share/livestack-workload-releases'),
                        help='directory that receives livestack-<sha8> when building from --commit')
    parser.add_argument('--name', help='release name override (default: release dir name)')
    parser.add_argument('--state-dir', help='publish into a local authority state dir directly')
    parser.add_argument('--authority', help='publish via HTTP(S) POST to this authority URL (admin token)')
    parser.add_argument('--token-file', help='file containing the admin bearer token (or env LIVESTACK_ADMIN_TOKEN)')
    parser.add_argument('--show-pubkey', action='store_true', help='print authority release public key hex and exit')
    args = parser.parse_args(argv)

    if args.show_pubkey:
        if not args.state_dir:
            raise SystemExit('--show-pubkey requires --state-dir')
        print(worker_releases.ReleaseStore(args.state_dir).public_key_hex())
        return 0

    release_dir = args.release_dir
    if args.commit:
        repo_root = NODE_PY.parent
        sha = subprocess.check_output(['git', '-C', str(repo_root), 'rev-parse', args.commit + '^{commit}'],
                                      text=True).strip()
        target = Path(args.out_root).expanduser().resolve() / f'livestack-{sha[:8]}'
        script = NODE_PY / 'scripts' / 'build-worker-release.py'
        subprocess.run([sys.executable, str(script), 'build', sha, '--out', str(target)], check=True)
        release_dir = str(target)
    if not release_dir:
        raise SystemExit('either --release-dir or --commit is required')
    cli_args = ['publish', '--release-dir', release_dir]
    if args.name:
        cli_args += ['--name', args.name]
    if args.state_dir:
        cli_args += ['--state-dir', args.state_dir]
    elif args.authority:
        cli_args += ['--authority', args.authority]
        if args.token_file:
            cli_args += ['--token-file', args.token_file]
    else:
        raise SystemExit('either --state-dir or --authority is required')
    return worker_releases.main(cli_args)


if __name__ == '__main__':
    raise SystemExit(main())
