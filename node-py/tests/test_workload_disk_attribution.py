"""A second process on the same volume must not be charged to the handler."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import time

import pytest

from livestack_node.workloads.transfer import InputTransfer
from livestack_node.workloads.worker import WorkloadWorker
from test_workload_worker import fleet, submit


MIB = 1024**2


@pytest.mark.parametrize('mode', ['sibling-writer', 'own-overrun', 'recovery', 'unsupported-link'])
def test_volume_delta_against_actual_native_workspace(fleet, tmp_path, mode):
    inside = mode == 'own-overrun'
    _, config, caller, digest = fleet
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
        job = submit(caller, digest, _need={'cpu': 1, 'disk_bytes': 2*MIB},
                     write_mb=12 if inside else 0)
        if mode == 'recovery':
            def interrupt(*_args):
                raise RuntimeError('stop after the real exit receipt')

            worker._attach_artifacts = interrupt
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(worker.step)
            try:
                deadline = time.monotonic()+20
                while not marker.exists() and not running.done() and time.monotonic() < deadline:
                    time.sleep(.02)
                assert marker.exists(), 'the native handler did not reach its barrier'
                with (tmp_path/'sibling-data').open('wb') as f:
                    for _ in range(32):
                        f.write(os.urandom(MIB))
                    f.flush()
                    os.fsync(f.fileno())
            finally:
                resume.touch()
            if mode == 'recovery':
                with pytest.raises(RuntimeError, match='stop after the real exit receipt'):
                    running.result(timeout=50)
                assert worker.journal.read()['phase'] == 'running'
                worker.close()
                worker = WorkloadWorker(config)
                worker.reconcile()
            else:
                assert running.result(timeout=50)
        outcome = caller.get(job['id'])
        resources = outcome['result']['result']['resources']
        assert outcome['result']['result']['exit_code'] == 0
        assert len(outcome['attempts']) == 1
        if inside or mode == 'unsupported-link':
            expected = 'at_or_above_limit' if inside else 'unsupported_entry'
            assert resources['disk_review'] == expected
            assert outcome['state'] == 'failed'
            assert resources['disk_delta_bytes'] >= 2*MIB
            assert outcome['result']['cause']['kind'] == 'disk'
            assert outcome['cause']['kind'] == 'disk_exhausted'
        else:
            assert outcome['state'] == 'succeeded', outcome['reason']
            assert resources['filesystem_delta_bytes'] >= 2*MIB
            assert 0 < resources['workspace_footprint_bytes'] < 2*MIB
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
