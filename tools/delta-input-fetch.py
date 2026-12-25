#!/usr/bin/env python3
"""Fetch an immutable workload input as a delta against the last one this host fetched.

A worker `input_mirror` command (livestack_node/workloads/input_mirror.py), called as

    delta-input-fetch.py --source [user@host:]/authority/objects --state DIR [--timeout N] <sha256> <destination>

Consecutive captured sources are nearly identical (measured 2026-12-10: 311 MB objects 51 KB apart), yet every
fetch moved the whole object. On a slow long-RTT path that is most of a build's wall time. This keeps ONE copy of the
last object (`DIR/basis`) and lets rsync send only the blocks that changed.

It never weakens anything: the digest is checked here before the copy becomes the basis and again by the worker, and
any non-zero exit makes the worker use its normal authority routes. `--source` is read over ssh with the host's own
login, so use it only between hosts that already trust each other. Storage is bounded: one basis plus one working copy
per running fetch; leftovers of a killed fetch are removed by the next one.
"""
import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

STALE_SECONDS = 3600


def sha256(path):
    hasher = hashlib.sha256()
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(1024*1024), b''):
            hasher.update(chunk)
    return hasher.hexdigest()


def fetch(source, state, digest, destination, timeout, rsync='/usr/bin/rsync'):
    if not re.fullmatch('[0-9a-f]{64}', digest):
        raise ValueError('digest must be 64 lowercase hex characters')
    state = Path(state).expanduser()
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    for leftover in state.glob('work-*'):
        try:
            if time.time()-leftover.stat().st_mtime > max(STALE_SECONDS, timeout):
                shutil.rmtree(leftover)
        except FileNotFoundError:
            pass    # another fetch finished or removed it
    basis = state/'basis'
    # rsync writes beside its target, so it works in our directory, never in the worker's strict input cache.
    with tempfile.TemporaryDirectory(prefix='work-', dir=state) as work:
        target = Path(work)/digest
        if basis.is_file():
            shutil.copyfile(basis, target)
        command = [rsync, '-z', '--timeout=60']
        if ':' in source:
            # -F /dev/null: a person's ssh config must not decide whether a service can fetch. On the first Mac it
            # included a file on an external volume, which launchd jobs may not read, and ssh refused to start.
            command += ['-e', 'ssh -F /dev/null -o BatchMode=yes -o ConnectTimeout=20']
        # -I: never skip on equal size and time; the basis is expected to look like the object.
        subprocess.run([*command, '-I', f'{source.rstrip("/")}/{digest}', str(target)], check=True, timeout=timeout,
                       stdin=subprocess.DEVNULL)
        if sha256(target) != digest:
            raise ValueError('fetched object does not match its digest')
        shutil.copyfile(target, destination)
        os.replace(target, basis)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', required=True)
    parser.add_argument('--state', required=True)
    parser.add_argument('--timeout', type=int, default=240)
    parser.add_argument('digest')
    parser.add_argument('destination')
    args = parser.parse_args()
    try:
        fetch(args.source, args.state, args.digest, args.destination, args.timeout)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print('delta input fetch failed: %s' % error, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
