import os
import signal
import subprocess
import sys

import pytest

from livestack_node import exclusive_run as runner
from livestack_node.client import LeaseLost


def grant(monkeypatch, post):
    monkeypatch.setattr(runner, '_admit', lambda *a, **kw: (
        dict(granted=True, device_id='tower/gpu0', lease_id='owned-lease'), 'http://broker'))
    monkeypatch.setattr(runner, '_post', post)


def execute(command, **kwargs):
    return runner.run(command, device_id='tower/gpu0', owner='test-owner',
        broker='http://broker', min_free_bytes=1, heartbeat_seconds=.02, **kwargs)


def test_refusal_does_not_start_child(monkeypatch, tmp_path):
    marker = tmp_path / 'started'
    monkeypatch.setattr(runner, '_admit', lambda *a, **kw: (
        dict(granted=False, reason='busy'), 'http://broker'))
    with pytest.raises(LeaseLost):
        execute([sys.executable, '-c', f'open({str(marker)!r},"w").close()'])
    assert not marker.exists()


def test_wait_seconds_also_waits_in_line(monkeypatch):
    seen = {}
    monkeypatch.setattr(runner, '_admit', lambda *a, **kw: (
        seen.update(kw) or dict(granted=False, reason='busy'), 'http://broker'))
    with pytest.raises(LeaseLost):
        execute([sys.executable, '-c', 'pass'], wait_seconds=600)
    assert seen['queue_wait_s'] == 600 and seen['wait_timeout_s'] == 600
    with pytest.raises(LeaseLost):
        execute([sys.executable, '-c', 'pass'], wait_seconds=7200)
    assert seen['queue_wait_s'] == runner.ADMIT_WAIT_MAX_S == 3600


def test_failed_child_releases_and_receives_lease_environment(monkeypatch):
    calls = []
    grant(monkeypatch, lambda path, body: (calls.append(path) or {'ok': True}))
    code = 'import os;assert os.environ["HARMONY_DEVICE_LEASE_ID"]=="owned-lease";raise SystemExit(7)'
    assert execute([sys.executable, '-c', code]) == 7
    assert calls[0].endswith('/heartbeat') and calls[-1].endswith('/release')


def test_lease_loss_stops_real_child_before_release(monkeypatch, tmp_path):
    marker = tmp_path / 'pid'
    beats = []

    def post(path, body):
        if path.endswith('/heartbeat'):
            beats.append(1)
            return {'ok': len(beats) == 1}
        pid = int(marker.read_text())
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        return {'ok': True}

    grant(monkeypatch, post)
    code = f'import os,time;open({str(marker)!r},"w").write(str(os.getpid()));time.sleep(30)'
    with pytest.raises(LeaseLost, match='heartbeat refused'):
        execute([sys.executable, '-c', code])
    assert len(beats) == 2


def test_timeout_stops_child_and_releases(monkeypatch):
    calls = []
    grant(monkeypatch, lambda path, body: (calls.append(path) or {'ok': True}))
    assert execute([sys.executable, '-c', 'import time;time.sleep(30)'], max_seconds=.05) == 124
    assert calls[-1].endswith('/release')


def test_initial_heartbeat_refusal_releases_without_starting_child(monkeypatch, tmp_path):
    calls = []
    marker = tmp_path / 'started'
    grant(monkeypatch, lambda path, body: (
        calls.append(path) or {'ok': path.endswith('/release')}))
    with pytest.raises(LeaseLost, match='initial'):
        execute([sys.executable, '-c', f'open({str(marker)!r},"w").close()'])
    assert not marker.exists() and calls[-1].endswith('/release')


def test_signal_during_acquisition_cancels_pending_request(monkeypatch):
    calls = []
    def pending(*args, **kwargs):
        os.kill(os.getpid(), signal.SIGTERM)
        raise AssertionError('interruption must escape the blocking acquisition')
    monkeypatch.setattr(runner, '_admit', pending)
    monkeypatch.setattr(runner, '_post', lambda path, body: calls.append((path, body)) or {'ok': True})
    assert execute([sys.executable, '-c', 'raise AssertionError()']) == 143
    assert calls[-1][0].endswith('/cancel') and calls[-1][1] == {'owner': 'test-owner'}


def test_one_transient_heartbeat_timeout_does_not_kill_owned_real_child(monkeypatch,tmp_path):
    marker=tmp_path/'completed';beats=[];released=[]
    def post(path,body):
        if path.endswith('/heartbeat'):
            beats.append(1)
            if len(beats)==2:raise TimeoutError('one late response within valid lease')
        else:released.append(path)
        return {'ok':True}
    grant(monkeypatch,post)
    code=f'import time;time.sleep(.6);open({str(marker)!r},"w").close()'
    assert execute([sys.executable,'-c',code])==0
    assert marker.exists() and len(beats)>=3 and released[-1].endswith('/release')
