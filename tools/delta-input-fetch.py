#!/usr/bin/env python3
"""Fetch an immutable workload input as a delta against the last one this host fetched.

A worker `input_mirror` command (livestack_node/workloads/input_mirror.py), called as

    delta-input-fetch.py --source [user@host:]/authority/objects --state DIR [--timeout N] [--yakgrid-gzip] [--reference FILE] <sha256> <destination>

Consecutive captured sources are nearly identical (measured 2026-12-10: 311 MB objects 51 KB apart), yet every
fetch moved the whole object. On a slow long-RTT path that is most of a build's wall time. This keeps ONE copy of the
last object (`DIR/basis`) and lets rsync send only the blocks that changed.

It never weakens anything: the digest is checked here before the copy becomes the basis and again by the worker, and
any non-zero exit makes the worker use its normal authority routes. `--source` is read over ssh with the host's own
login, so use it only between hosts that already trust each other. In --yakgrid-gzip mode the basis is the uncompressed
archive. Each fetch uses a private working directory. Later fetches reclaim stale work after a timeout.
"""
import argparse
import gzip
import hashlib
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

STALE_SECONDS = 3600

# The YakGrid gzip stream is deterministic, but an early edit can change
# most of its compressed blocks. Give rsync the tar bytes on both ends.
# This runs as an SSH rsync sender on the trusted object host. Nothing is
# installed there. No paths from the archive are opened or extracted.
GZIP_SENDER = """
import gzip, os, re, subprocess, sys, tempfile

args = sys.argv[1:]
name = os.path.basename(args[-1])
if args[:2] != ['--server', '--sender'] or not re.fullmatch('[a-f0-9]{64}', name):
    sys.exit('expected one digest on the sending side')
with open(args[-1], 'rb') as src:
    if src.read(2) != b'\\x1f\\x8b':
        os.execvp('rsync', ['rsync', *args])
with tempfile.TemporaryDirectory(prefix='livestack-send-') as work:
    plain = os.path.join(work, name)
    with gzip.open(args[-1], 'rb') as src, open(plain, 'xb') as dst:
        for chunk in iter(lambda: src.read(1024*1024), b''):
            if dst.tell() + len(chunk) > 2*1024**3:
                sys.exit('gzip input exceeds 2 GiB expanded')
            dst.write(chunk)
    sys.exit(subprocess.call(['rsync', *args[:-1], plain]))
"""


def sha256(path):
    hasher = hashlib.sha256()
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(1024*1024), b''):
            hasher.update(chunk)
    return hasher.hexdigest()


def fetch(source, state, digest, destination, timeout, rsync='/usr/bin/rsync', *, yakgrid_gzip=False, reference=None):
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
        if reference:
            # A second archive layout can share little with the most recent fetch.
            # Append its comparison bytes privately. rsync replaces the entire target.
            with Path(reference).expanduser().open('rb') as src, target.open('ab') as dst:
                shutil.copyfileobj(src, dst, 1024*1024)
        command = [rsync, '-z', '--timeout=60']
        if yakgrid_gzip:
            if ':' not in source:
                raise ValueError('--yakgrid-gzip needs an SSH source')
            command += ['--rsync-path=python3 -c '+shlex.quote(GZIP_SENDER)]
        if ':' in source:
            # -F /dev/null: a person's ssh config must not decide whether a service can fetch. On the first Mac it
            # included a file on an external volume, which launchd jobs may not read, and ssh refused to start.
            command += ['-e', 'ssh -F /dev/null -o BatchMode=yes -o ConnectTimeout=20']
        # -I: never skip on equal size and time; the basis is expected to look like the object.
        subprocess.run([*command, '-I', f'{source.rstrip("/")}/{digest}', str(target)], check=True, timeout=timeout,
                       stdin=subprocess.DEVNULL)
        payload = target
        if sha256(target) != digest:
            if yakgrid_gzip:
                payload = Path(work)/'encoded'
                # Match workloads.archive.capture exactly, including the empty filename.
                with target.open('rb') as src, payload.open('xb') as raw:
                    with gzip.GzipFile(filename='', mode='wb', fileobj=raw, compresslevel=3, mtime=0) as dst:
                        shutil.copyfileobj(src, dst, 1024*1024)
            if not yakgrid_gzip or sha256(payload) != digest:
                raise ValueError('fetched object does not match its digest')
        shutil.copyfile(payload, destination)
        os.replace(target, basis)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', required=True)
    parser.add_argument('--state', required=True)
    parser.add_argument('--timeout', type=int, default=240)
    parser.add_argument('--yakgrid-gzip', action='store_true',
                        help='compare uncompressed YakGrid archives via an SSH sender with Python 3')
    parser.add_argument('--reference', help='file of extra local comparison bytes for alternating archive layouts')
    parser.add_argument('digest')
    parser.add_argument('destination')
    args = parser.parse_args()
    try:
        fetch(args.source, args.state, args.digest, args.destination, args.timeout,
              yakgrid_gzip=args.yakgrid_gzip, reference=args.reference)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print('delta input fetch failed: %s' % error, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
