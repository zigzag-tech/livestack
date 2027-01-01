"""tools/delta-input-fetch.py with the real rsync, over a local source directory."""
import gzip
import hashlib
import io
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys

import pytest

TOOL = Path(__file__).resolve().parents[2]/'tools'/'delta-input-fetch.py'
pytestmark = pytest.mark.skipif(not os.path.exists('/usr/bin/rsync'), reason='rsync is not installed')


@pytest.fixture
def rig(tmp_path):
    source, state = tmp_path/'objects', tmp_path/'state'
    source.mkdir()

    def put(data):
        digest = hashlib.sha256(data).hexdigest()
        (source/digest).write_bytes(data)
        return digest

    def fetch(digest, name='out'):
        out = tmp_path/name
        out.write_bytes(b'')   # the worker hands over an existing empty temporary
        run = subprocess.run([sys.executable, str(TOOL), '--source', str(source), '--state', str(state), digest, str(out)],
                             capture_output=True, text=True, timeout=60)
        return run, out.read_bytes()
    return put, fetch, source, state


def test_consecutive_objects_arrive_exactly_and_only_one_basis_is_kept(rig):
    put, fetch, _source, state = rig
    first = os.urandom(2_000_000)
    for data in (first, first[:900_000]+b'inserted'+first[900_000:], os.urandom(1000), b'', first):
        run, got = fetch(put(data))
        assert run.returncode == 0, run.stderr
        assert got == data
        assert [p.name for p in state.iterdir()] == ['basis'] and (state/'basis').read_bytes() == data


def test_a_wrong_or_missing_object_fails_and_leaves_the_basis_alone(rig):
    put, fetch, source, state = rig
    good = put(b'good'*1000)
    assert fetch(good)[0].returncode == 0
    corrupt = put(b'real'*1000)
    (source/corrupt).write_bytes(b'fake'*1000)
    for digest, why in ((corrupt, 'does not match'), ('0'*64, 'failed'), ('../basis', '64 lowercase')):
        run, got = fetch(digest)
        assert run.returncode == 1 and why in run.stderr and got == b''
    assert (state/'basis').read_bytes() == b'good'*1000 and len(list(state.iterdir())) == 1


def test_a_killed_fetch_leaves_nothing_behind_for_long(rig):
    put, fetch, _source, state = rig
    stale, live = state/'work-dead', state/'work-live'
    for path in (stale, live):
        path.mkdir(parents=True)
    os.utime(stale, (1, 1))
    assert fetch(put(b'x'))[0].returncode == 0
    assert not stale.exists() and live.exists()


def test_gzip_deltas_compare_uncompressed_bytes_and_reproduce_the_digest(tmp_path, rig, monkeypatch):
    put, _, source, state = rig
    # Exercise the real rsync client and sender. Only the SSH hop is local.
    ssh = tmp_path/'ssh'
    ssh.write_text('#!/bin/sh\nwhile [ "$1" = "-F" ] || [ "$1" = "-o" ]; do shift 2; done\n'
                   'test "$1" = "test-peer" || exit 2\nshift\nexec sh -c "$*"\n')
    ssh.chmod(0o700)
    monkeypatch.setenv('PATH', f'{tmp_path}:'+os.environ['PATH'])
    out = tmp_path/'out'

    def fetch(data, expected=0):
        out.write_bytes(b'')
        run = subprocess.run([sys.executable, str(TOOL), '--yakgrid-gzip', '--source', f'test-peer:{source}',
                              '--state', str(state), put(data), str(out)], capture_output=True, text=True, timeout=60)
        assert run.returncode == expected, run.stderr
        assert out.read_bytes() == (b'' if expected else data)

    def pack(data, stamp=0):
        b = io.BytesIO()
        with gzip.GzipFile(filename='', mode='wb', fileobj=b, compresslevel=3, mtime=stamp) as g:
            g.write(data)
        return b.getvalue()

    first = os.urandom(1_000_000)
    changed = first[:100_000]+b'edit'+first[100_000:]
    fetch(pack(first))
    assert (state/'basis').read_bytes() == first
    fetch(pack(changed))
    assert (state/'basis').read_bytes() == changed
    # A noncanonical gzip cannot be reproduced. Fall back without replacing the last good basis.
    fetch(pack(first, stamp=1), expected=1)
    assert (state/'basis').read_bytes() == changed
    fetch(b'uncompressed object')
    assert (state/'basis').read_bytes() == b'uncompressed object'


def test_reference_supplies_another_layout_without_becoming_the_next_basis(tmp_path, rig):
    put, fetch, source, state = rig
    assert fetch(put(b'last'))[0].returncode == 0
    reference = tmp_path/'reference'
    reference.write_bytes(b'other layout')
    probe = tmp_path/'rsync'
    probe.write_text('#!/bin/bash\nset -eu\ntest "$(cat "${!#}")" = "lastother layout"\n'
                     'exec /usr/bin/rsync "$@"\n')
    probe.chmod(0o700)
    runpy.run_path(str(TOOL))['fetch'](str(source), state, put(b'next'), tmp_path/'out', 30,
                                      rsync=str(probe), reference=reference)
    assert (tmp_path/'out').read_bytes() == (state/'basis').read_bytes() == b'next'
    assert reference.read_bytes() == b'other layout'
