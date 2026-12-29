"""A second process on the same volume must not be charged to the handler."""
from concurrent.futures import ThreadPoolExecutor
import os
import shutil
import tempfile
from pathlib import Path
import time

import pytest

from livestack_node.workloads.transfer import InputTransfer
from livestack_node.workloads.worker import WorkloadWorker
from test_workload_worker import fleet, submit


MIB = 1024**2


def test_handoff_renews_without_mutating_the_stopped_workspace(fleet, monkeypatch):
    from livestack_node.workloads.lease import LeaseKeeper

    _, config, caller, digest = fleet
    config['lease_interval'] = .08
    worker = WorkloadWorker(config)
    start = LeaseKeeper.start
    review = worker._review_stopped_disk
    running = []

    def observe_start(keeper):
        result = start(keeper)
        assert float(keeper.path.read_text()) > time.monotonic()
        running.append(keeper)
        return result

    def observe_handoff(*args, **kwargs):
        keeper, = running
        before = keeper.path.parent.stat().st_ctime_ns
        local = keeper.path.read_bytes()
        # Delay only our observation of a real supervised stop. The worker
        # must still renew with the authority while we measure and upload.
        for _ in range(2):
            last = keeper.deadline
            until = time.monotonic() + 3
            while keeper.deadline == last and not keeper.lost.is_set() and time.monotonic() < until:
                time.sleep(.01)
            assert keeper.deadline > last and not keeper.lost.is_set()
        assert keeper.path.parent.stat().st_ctime_ns == before
        assert keeper.path.read_bytes() == local == b'0'
        return review(*args, **kwargs)

    monkeypatch.setattr(LeaseKeeper, 'start', observe_start)
    monkeypatch.setattr(worker, '_review_stopped_disk', observe_handoff)
    try:
        job = submit(caller, digest, exit=0)
        assert worker.step()
        assert len(running) == 1 and running[0].stopped.is_set()
        assert caller.get(job['id'])['state'] == 'succeeded'
    finally:
        worker.close()


# The worker and unrelated writer share one volume. Keep unrelated test
# cleanup on the build disk from cancelling out the controlled increase.
@pytest.fixture
def shared_volume():
    with tempfile.TemporaryDirectory(dir='/dev/shm', prefix='disk-review-') as root:
        yield Path(root)


@pytest.mark.parametrize('mode', [
    'sibling-writer', 'own-overrun', 'recovery', 'unsupported-link',
    'docker-retry', 'docker-ok', 'docker-overrun', 'docker-recovery', 'docker-legacy', 'docker-changed', 'docker-before',
])
def test_volume_delta_against_stopped_workspace(fleet, tmp_path, shared_volume, mode):
    inside = mode in ('own-overrun', 'docker-overrun')
    recovery = mode in ('recovery', 'docker-recovery', 'docker-legacy', 'docker-changed', 'docker-before')
    docker = mode.startswith('docker-')
    retry = docker and mode != 'docker-ok'
    limit = 4*MIB
    _, config, caller, digest = fleet
    config['workspace'] = str(shared_volume/'attempts')
    need = {'cpu': 1, 'disk_bytes': limit}
    if docker:
        if not all(shutil.which(tool) for tool in ('rootlesskit', 'slirp4netns', 'newuidmap', 'dockerd')):
            pytest.skip('requires installed rootless Docker prerequisites')
        config['capacity']['memory_bytes'] = need['memory_bytes'] = 512*MIB
        config['handlers']['native.v1'].update(backend='rootless-docker', infrastructure_outputs=['artifact'])
    # Start the independent writer only after the wrapper has taken its baseline.
    script = tmp_path/'installed-handler.py'
    marker = tmp_path/'handler-ready'
    resume = tmp_path/'volume-changed'
    script.write_text(f"""from pathlib import Path
import time
if {mode == 'unsupported-link'!r}:
    Path('not-an-input').symlink_to({str(marker)!r})
Path({str(marker)!r}).touch()
deadline = time.monotonic()+20
while not Path({str(resume)!r}).exists():
    if time.monotonic() > deadline:
        raise TimeoutError('no volume writer')
    time.sleep(.02)
""" + script.read_text())
    worker = WorkloadWorker(config)
    try:
        job = submit(caller, digest, _need=need, exit=75 if retry else 0,
                     write_mb=8 if inside else 0)
        if recovery:
            def interrupt(*_args):
                raise RuntimeError('stop after the real exit receipt')

            if mode == 'docker-before':
                worker._review_stopped_disk = interrupt
            else:
                worker._attach_artifacts = interrupt
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(worker.step)
            try:
                deadline = time.monotonic()+20
                while not marker.exists() and not running.done() and time.monotonic() < deadline:
                    time.sleep(.02)
                assert marker.exists(), 'the native handler did not reach its barrier'
                with (shared_volume/'sibling-data').open('wb') as f:
                    for _ in range(12):
                        f.write(os.urandom(MIB))
                    f.flush()
                    os.fsync(f.fileno())
            finally:
                resume.touch()
            if recovery:
                with pytest.raises(RuntimeError, match='stop after the real exit receipt'):
                    running.result(timeout=50)
                record = worker.journal.read()
                assert record['phase'] == 'running'
                if docker:
                    private = worker.workspace/record['assignment']['attempt_id']/'docker-data'
                    assert private.exists() == (mode == 'docker-before')
                    assert ('disk_check' in record) == (mode != 'docker-before')
                if mode == 'docker-legacy':
                    record.pop('disk_scope', None)
                    worker.journal.write(record)
                if mode == 'docker-changed':
                    record['disk_check']['volume'] += 1
                    worker.journal.write(record)
                worker.close()
                worker = WorkloadWorker(config)
                worker.reconcile()
            else:
                assert running.result(timeout=50)
        outcome = caller.get(job['id'])
        resources = outcome['result']['result']['resources']
        assert outcome['result']['result']['exit_code'] == (75 if retry else 0)
        assert len(outcome['attempts']) == 1
        if mode in ('docker-legacy', 'docker-changed'):
            assert outcome['state'] == 'failed'
            assert outcome['cause']['kind'] == 'disk_exhausted'
            if mode == 'docker-legacy':
                assert 'disk_review' not in resources
            else:
                assert resources['disk_review'] == 'saved_check_mismatch'
        elif inside or mode == 'unsupported-link':
            expected = 'at_or_above_limit' if inside else 'unsupported_entry'
            assert resources['disk_review'] == expected
            assert outcome['state'] == 'failed'
            assert resources['disk_delta_bytes'] >= limit
            assert outcome['result']['cause']['kind'] == 'disk'
            assert outcome['cause']['kind'] == 'disk_exhausted'
        else:
            assert outcome['state'] == ('queued' if retry else 'succeeded'), (outcome['reason'], resources)
            if retry:
                assert outcome['result']['outcome'] == 'infrastructure'
                caller.request('jobs/'+job['id']+'/cancel', {})
            assert resources['filesystem_delta_bytes'] >= limit
            assert 0 < resources['workspace_footprint_bytes'] < limit
            assert 'disk_delta_bytes' not in resources
            artifact, = [item for item in outcome['result']['result']['artifacts'] if item['name'] == 'artifact']
            assert InputTransfer(caller).get(artifact['digest'], tmp_path/'retrieved').read_bytes() == b'captured bytes'
    finally:
        worker.close()


# Live timing cannot select missing counter combinations or drive the
# walk to its precise limits. These controls exercise those boundaries.
@pytest.mark.parametrize('change', [
    {'disk_delta_basis': None}, {'disk_delta_bytes': True}, {'disk_delta_bytes': 9},
    {'oom_kill': 1}, {'pids_max_events': 1}, {'oom_kill': None},
    {'pids_max_events': False}, {'resource_evidence': 'none'},
])
def test_only_explicit_clean_volume_readings_are_reviewable(change):
    from livestack_node.workloads.workspace_footprint import disputed_volume

    assignment = {'spec': {'need': {'disk_bytes': 10}}}
    data = dict(oom_kill=0, pids_max_events=0, disk_delta_basis='statvfs', disk_delta_bytes=10)
    result = dict(exit_code=0, resources=data)
    assert disputed_volume(assignment, result)
    assert not disputed_volume(assignment, dict(result, resources={**data, **change}))
    assert not disputed_volume(dict(assignment, environment={}), result)
    assert not disputed_volume(assignment, dict(result, exit_code=7))


@pytest.mark.parametrize('reason', ['inspection_budget', 'inspection_depth', 'inspection_unavailable'])
def test_incomplete_walk_keeps_the_same_disk_limit(tmp_path, reason):
    from livestack_node.workloads import workspace_footprint as review
    from livestack_node.workloads.causes import limit_breach

    key = 'a'*32
    root = tmp_path/key
    if reason == 'inspection_budget':
        root.mkdir()
        for index in range(review.MAX_ENTRIES):
            (root/str(index)).touch()
    if reason == 'inspection_depth':
        (root/('/'.join(['deep']*(review.MAX_DEPTH+1)))).mkdir(parents=True)
    data = dict(oom_kill=0, pids_max_events=0, disk_delta_basis='statvfs', disk_delta_bytes=9*MIB)
    need = {'disk_bytes': 8*MIB}
    assignment = {'attempt_id': key, 'spec': {'need': need}}
    result = dict(exit_code=0, resources=data)
    checked = review.review_stopped_workspace(tmp_path, assignment, result)
    assert checked['resources']['disk_review'] == reason
    assert limit_breach(checked, need) == limit_breach(result, need)
    assert checked['resources']['disk_delta_bytes'] == 9*MIB


# A real daemon cannot deterministically produce these corrupt checkpoints.
@pytest.mark.parametrize('change', [
    {'attempt': 'b'*32}, {'code': False}, {'code': 7}, {'review': 'at_or_above_limit'},
    {'volume': False}, {'retained': True}, {'retained': 0}, {'retained': 8*MIB},
])
def test_bad_checkpoint_cannot_clear_a_disk_breach(tmp_path, change):
    from livestack_node.workloads import workspace_footprint as review
    from livestack_node.workloads.causes import limit_breach

    need = {'disk_bytes': 8*MIB}
    assignment = {'attempt_id': 'a'*32, 'spec': {'need': need}}
    result = dict(exit_code=75, resources=dict(oom_kill=0, pids_max_events=0,
                  disk_delta_basis='statvfs', disk_delta_bytes=9*MIB))
    assert not review.disputed_volume(assignment, result)
    assert review.disputed_volume(assignment, result, private_docker=True)
    assert not review.disputed_volume(dict(assignment, environment={}), result, private_docker=True)
    assert not review.disputed_volume(assignment, dict(result, exit_code=7), private_docker=True)
    check = dict(attempt='a'*32, code=75, volume=9*MIB, review='below_limit', retained=4096)
    check.update(change)
    checked = review.review_stopped_workspace(tmp_path, assignment, result, private_docker=True,
                                              recovered={'disk_check': check})
    assert checked['resources']['disk_review'].startswith('saved_check_')
    assert limit_breach(checked, need) == limit_breach(result, need)
