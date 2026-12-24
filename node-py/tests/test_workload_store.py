"""Real SQLite transactions and independent clients, no emulated lease store."""
from concurrent.futures import ThreadPoolExecutor
import json
import json
import sqlite3

import pytest

from livestack_node.workloads.model import Limits, WorkloadError, encode
from livestack_node.workloads.store import WorkloadStore


@pytest.fixture
def harness(tmp_path):
    now = [1000.0]
    path = tmp_path / 'authority.db'
    store = WorkloadStore(path, handlers={'test.v1', 'build.v1'}, clock=lambda: now[0])
    return store, now, path


def request(key='one', *, handler='test.v1', need=None, **extra):
    return dict(version=1, key=key, handler=handler, input_digest='a'*64,
                need=need or {'cpu': 2, 'ram': 4}, **extra)


def register(store, worker='w1', host='host1', boot='boot1', *, cpu=4, ram=8, handlers=None, cleaned=()):
    return store.register(worker, host, boot, dict(
        capacity={'cpu': cpu, 'ram': ram}, available={'cpu': cpu, 'ram': ram},
        labels={'os': 'linux'}, handlers=handlers or ['test.v1', 'build.v1'], ready=True), cleaned=cleaned)


def complete(store, a, outcome='succeeded', **kwargs):
    return store.complete(a['worker'], a['boot'], a['attempt_id'], a['fence'],
                          input_digest=kwargs.get('digest', 'a'*64), outcome=outcome,
                          result=kwargs.get('result', {'exit_code': 0, 'resources': {
                              'oom_kill': 0, 'pids_max_events': 0}}))


def test_durable_idempotent_submission_and_principal_scope(harness):
    store, now, path = harness
    job = store.submit('alice', request())
    reopened = WorkloadStore(path, handlers={'test.v1'}, clock=lambda: now[0])
    assert reopened.submit('alice', request())['id'] == job['id']
    assert reopened.submit('bob', request())['id'] != job['id']
    with pytest.raises(WorkloadError, match='different inputs'):
        reopened.submit('alice', request(payload={'changed': True}))
    with pytest.raises(WorkloadError, match='not found'):
        reopened.get('bob', job['id'])
    assert 'priority' not in job['spec'], 'legacy request identity stays byte-compatible'


def test_independent_connections_do_not_double_reserve_physical_ram(harness):
    store, now, path = harness
    register(store, 'linux', 'same-physical-host', cpu=16, ram=8)
    register(store, 'wsl', 'same-physical-host', cpu=16, ram=8)
    a = store.submit('owner', request('test', need={'cpu': 2, 'ram': 6}))
    b = store.submit('owner', request('build', handler='build.v1', need={'cpu': 2, 'ram': 6}))
    def claim(worker):
        client = WorkloadStore(path, handlers={'test.v1', 'build.v1'}, clock=lambda: now[0])
        return client.claim(worker, 'boot1')
    with ThreadPoolExecutor(2) as pool:
        claims = list(pool.map(claim, ['linux', 'wsl']))
    assert len([c for c in claims if c]) == 1
    states = [store.get('owner', j['id'])['state'] for j in [a,b]]
    assert sorted(states) == ['queued', 'running']
    held = next(c for c in claims if c)
    assert claim(held['worker'])['attempt_id'] == held['attempt_id']


def test_two_physical_hosts_can_execute_concurrently(harness):
    store, _, _ = harness
    register(store)
    register(store, 'w2', 'host2')
    for k in ['one', 'two']:
        store.submit('owner', request(k))
    a, b = store.claim('w1', 'boot1'), store.claim('w2', 'boot1')
    assert a and b and a['job_id'] != b['job_id']


def test_later_high_priority_job_is_claimed_before_older_batch_work(harness):
    store, now, _ = harness
    register(store)
    older = store.submit('owner', request('older'))
    now[0] += 1
    urgent = store.submit('owner', request('urgent', priority=12000))
    claimed = store.claim('w1', 'boot1')
    assert claimed['job_id'] == urgent['id']
    assert store.get('owner', older['id'])['state'] == 'queued'


def test_placement_excludes_workers_without_requested_handler(harness):
    store, _, _ = harness
    register(store, handlers=['build.v1'])
    job = store.submit('owner', request())
    assert store.claim('w1', 'boot1') is None
    observed = store.get('owner', job['id'])
    assert observed['state'] == 'queued'
    assert observed['reason'] == 'no fresh worker advertises handler test.v1'
    assert 'w1' not in observed['reason']


def test_placement_refusal_lists_only_compatible_workers(harness):
    store, _, _ = harness
    register(store, 'runner', 'runner-host', boot='runner-boot', handlers=['test.v1'])
    first = store.submit('owner', request('running'))
    assert store.claim('runner', 'runner-boot')['job_id'] == first['id']
    register(store, 'stager', 'stager-host', boot='stager-boot', handlers=['build.v1'])
    waiting = store.submit('owner', request('waiting'))
    assert store.claim('stager', 'stager-boot') is None
    reason = store.get('owner', waiting['id'])['reason']
    assert 'runner' in reason and 'worker holds an active attempt or cleanup' in reason
    assert 'stager' not in reason and 'handler not installed' not in reason


def test_authority_restart_requires_reconciliation_and_keeps_claim(harness):
    store, now, path = harness
    register(store, ram=4)
    j = store.submit('owner', request())
    a = store.claim('w1', 'boot1')
    reopened = WorkloadStore(path, handlers={'test.v1'}, clock=lambda: now[0])
    reopened.recover()
    assert reopened.claim('w1', 'boot1') is None
    register(reopened, ram=4, handlers=['test.v1'])
    assert reopened.claim('w1', 'boot1')['attempt_id'] == a['attempt_id']
    assert complete(reopened, a)['state'] == 'succeeded'
    assert reopened.get('owner', j['id'])['result']['result'] == {
        'exit_code': 0, 'resources': {'oom_kill': 0, 'pids_max_events': 0}}


def test_expiry_fences_results_and_retains_capacity_until_cleanup(harness):
    store, now, _ = harness
    register(store)
    job = store.submit('owner', request())
    a = store.claim('w1', 'boot1')
    now[0] += 121
    register(store, 'w2', 'host2')
    b = store.claim('w2', 'boot1')
    assert b['fence'] == a['fence'] + 1
    with pytest.raises(WorkloadError, match='fenced'):
        complete(store, a)
    report = register(store)
    assert not report['ready']
    assert report['cleanup'] == [a['attempt_id']]
    assert store.claim('w1', 'boot1') is None
    assert register(store, cleaned=[a['attempt_id']])['ready']
    assert complete(store, b)['state'] == 'succeeded'
    assert store.get('owner', job['id'])['fence'] == 2


def test_job_deadline_expires_queued_and_fences_running_work(harness):
    store, now, _ = harness
    queued = store.submit('owner', request('queued-deadline', deadline=now[0] + 5))
    now[0] += 6
    assert store.get('owner', queued['id'])['state'] == 'expired'
    assert store.get('owner', queued['id'])['reason'] == 'execution deadline expired'

    register(store)
    running = store.submit('owner', request('running-deadline', deadline=now[0] + 4000))
    attempt = store.claim('w1', 'boot1')
    assert attempt['job_id'] == running['id']
    now[0] += 4001
    assert store.get('owner', running['id'])['state'] == 'expired'
    with pytest.raises(WorkloadError, match='fenced'):
        complete(store, attempt)
    report = register(store)
    assert not report['ready']
    assert report['cleanup'] == [attempt['attempt_id']]


def test_queued_job_expires_when_estimate_no_longer_fits_deadline(harness):
    store, now, _ = harness
    queued = store.submit('owner', request(
        'queued-fit', deadline=now[0] + 100, estimate_seconds=90))
    now[0] += 10
    assert store.get('owner', queued['id'])['state'] == 'queued', (
        'an estimate that exactly fits the remaining window is still schedulable')
    now[0] += 1
    expired = store.get('owner', queued['id'])
    assert expired['state'] == 'expired'
    assert expired['reason'] == 'estimated execution cannot fit remaining deadline (89s < 90s)'
    assert expired['attempts'] == [], 'placement expiry must not invent execution evidence'


def test_running_job_keeps_its_absolute_deadline_after_estimate_window_erodes(harness):
    store, now, _ = harness
    register(store)
    running = store.submit('owner', request(
        'running-fit', deadline=now[0] + 100, estimate_seconds=90))
    attempt = store.claim('w1', 'boot1')
    assert attempt['job_id'] == running['id']
    now[0] += 20
    assert store.get('owner', running['id'])['state'] == 'running', (
        'the estimate is an admission bound, not a new deadline for work already running')
    assert complete(store, attempt)['state'] == 'succeeded'


def test_worker_boot_change_does_not_free_owned_processes(harness):
    store, _, _ = harness
    register(store)
    store.submit('owner', request())
    a = store.claim('w1', 'boot1')
    assert not register(store, boot='boot2')['ready']
    with pytest.raises(WorkloadError, match='session'):
        store.heartbeat('w1', 'boot1', a['attempt_id'], a['fence'])
    assert register(store, boot='boot2', cleaned=[a['attempt_id']])['ready']
    b = store.claim('w1', 'boot2')
    assert b['fence'] == 2


def test_only_infrastructure_retries_and_two_attempt_limit(harness):
    store, _, _ = harness
    register(store)
    job = store.submit('owner', request())
    for fence in range(1, 3):
        a = store.claim('w1', 'boot1')
        assert a['fence'] == fence
        done = complete(store, a, 'infrastructure')
        assert done['state'] == ('queued' if fence < 2 else 'failed')
        assert complete(store, a, 'infrastructure')['state'] == done['state']
    assert store.claim('w1', 'boot1') is None
    assert len(store.get('owner', job['id'])['attempts']) == 2
    j = store.submit('owner', request('product-failure'))
    a = store.claim('w1', 'boot1')
    assert complete(store, a, 'product_failure')['state'] == 'failed'
    assert len(store.get('owner', j['id'])['attempts']) == 1


def test_a_breach_of_the_jobs_own_memory_need_fails_without_retry(harness):
    store, _, _ = harness
    register(store)
    job = store.submit('owner', request('oom'))
    a = store.claim('w1', 'boot1')
    done = complete(store, a, 'infrastructure', result={'exit_code': -9, 'resources': {
        'oom_kill': 1, 'memory_peak_bytes': 6472464832}})
    assert done['state'] == 'failed'
    assert done['reason'].startswith('resource limit: memory peak 6472464832 bytes reached the job')
    assert store.claim('w1', 'boot1') is None and len(store.get('owner', job['id'])['attempts']) == 1
    # Control: an infrastructure end WITHOUT a limit breach still retries.
    store.submit('owner', request('lost'))
    b = store.claim('w1', 'boot1')
    assert complete(store, b, 'infrastructure', result={'exit_code': -9, 'resources': {'oom_kill': 0}})['state'] == 'queued'


def test_wrong_digest_or_modified_completion_is_rejected(harness):
    store, _, _ = harness
    register(store)
    store.submit('owner', request())
    a = store.claim('w1', 'boot1')
    with pytest.raises(WorkloadError, match='digest'):
        complete(store, a, digest='b'*64)
    assert complete(store, a)['state'] == 'succeeded'
    assert complete(store, a)['state'] == 'succeeded'
    with pytest.raises(WorkloadError, match='fenced'):
        complete(store, a, result={'exit_code': 0, 'resources': {
            'oom_kill': 0, 'pids_max_events': 0}, 'marker': 'modified'})


@pytest.mark.parametrize('result', [
    {'exit_code': 0, 'resources': {'oom_kill': 0}},
    {'exit_code': 0, 'resources': {'oom_kill': False, 'pids_max_events': 0}},
    {'exit_code': True, 'resources': {'oom_kill': 0, 'pids_max_events': 0}},
    {'exit_code': 0, 'resources': []},
    {'exit_code': 0, 'resources': {'oom_kill': 0, 'pids_max_events': 1}},
    {'exit_code': 1, 'resources': {'oom_kill': 0, 'pids_max_events': 0}},
    {'exit_code': 0, 'resources': {'oom_kill': 0, 'pids_max_events': 0, 'resource_evidence': 'none'}},
])
def test_succeeded_requires_a_complete_clean_exit_receipt(harness, result):
    store, _, _ = harness
    register(store)
    job = store.submit('owner', request())
    attempt = store.claim('w1', 'boot1')
    with pytest.raises(WorkloadError, match='successful_completion_receipt_invalid'):
        complete(store, attempt, result=result)
    assert store.get('owner', job['id'])['state'] == 'running'
    assert store.get('owner', job['id'])['attempts'][0]['state'] == 'running'


def test_succeeded_rejects_a_disk_limit_breach(harness):
    store, _, _ = harness
    store.register('w1', 'host1', 'boot1', {
        'capacity': {'cpu': 4, 'ram': 8, 'disk_bytes': 20},
        'available': {'cpu': 4, 'ram': 8, 'disk_bytes': 20},
        'labels': {'os': 'linux'}, 'handlers': ['test.v1', 'build.v1'], 'ready': True,
    })
    job = store.submit('owner', request(need={'cpu': 2, 'ram': 4, 'disk_bytes': 10}))
    attempt = store.claim('w1', 'boot1')
    with pytest.raises(WorkloadError, match='successful_completion_receipt_invalid'):
        complete(store, attempt, result={'exit_code': 0, 'resources': {
            'oom_kill': 0, 'pids_max_events': 0, 'disk_delta_bytes': 10}})
    assert store.get('owner', job['id'])['state'] == 'running'


def test_success_metadata_is_persisted_with_the_exact_receipt(harness):
    store, _, _ = harness
    register(store)
    job = store.submit('owner', request())
    attempt = store.claim('w1', 'boot1')
    completed = complete(store, attempt)
    metadata = {'attribution': 'workload', 'reason': 'handler_exit_code_zero', 'cause': {
        'kind': 'succeeded', 'retry': 'no',
        'evidence': {'exit_code': 0, 'oom_kill': 0, 'pids_max_events': 0}}}
    assert completed['state'] == 'succeeded'
    assert {key: completed['result'][key] for key in metadata} == metadata
    assert completed['cause'] == metadata['cause']
    assert completed['reason'] == metadata['reason']


def test_legacy_clean_success_projects_metadata_without_replay(harness):
    store, _, path = harness
    register(store)
    job = store.submit('owner', request())
    attempt = store.claim('w1', 'boot1')
    completed = complete(store, attempt)
    legacy_completion = {key: value for key, value in completed['result'].items()
                         if key not in ('attribution', 'reason', 'cause')}
    with store.transaction() as db:
        db.execute('UPDATE attempts SET result=? WHERE id=?',
                   (encode(legacy_completion, store.limits.record_bytes), attempt['attempt_id']))
        db.execute('UPDATE jobs SET result=?,reason=NULL,cause=? WHERE id=?',
                   (encode(legacy_completion, store.limits.record_bytes),
                    encode({'kind': 'succeeded', 'retry': 'no', 'evidence': {}}, 2048), job['id']))

    projected = store.get('owner', job['id'])
    assert projected['result']['attribution'] == 'workload'
    assert projected['result']['reason'] == projected['reason'] == 'handler_exit_code_zero'
    assert projected['cause']['evidence'] == {'exit_code': 0, 'oom_kill': 0, 'pids_max_events': 0}
    with sqlite3.connect(path) as db:
        stored = json.loads(db.execute('SELECT result FROM jobs WHERE id=?', (job['id'],)).fetchone()[0])
    assert 'attribution' not in stored and 'cause' not in stored


def test_replayed_legacy_success_upgrades_from_its_persisted_receipt(harness):
    store, _, _ = harness
    register(store)
    job = store.submit('owner', request())
    attempt = store.claim('w1', 'boot1')
    completed = complete(store, attempt)
    legacy_completion = {key: value for key, value in completed['result'].items()
                         if key not in ('attribution', 'reason', 'cause')}
    with store.transaction() as db:
        db.execute('UPDATE attempts SET result=? WHERE id=?',
                   (encode(legacy_completion, store.limits.record_bytes), attempt['attempt_id']))
        db.execute('UPDATE jobs SET result=?,reason=NULL,cause=? WHERE id=?',
                   (encode(legacy_completion, store.limits.record_bytes),
                    encode({'kind': 'succeeded', 'retry': 'no', 'evidence': {}}, 2048), job['id']))

    replayed = complete(store, attempt)
    assert replayed['state'] == 'succeeded'
    assert replayed['result']['attribution'] == 'workload'
    assert replayed['result']['reason'] == 'handler_exit_code_zero'
    assert replayed['cause']['evidence'] == {'exit_code': 0, 'oom_kill': 0, 'pids_max_events': 0}


def test_cancel_fences_but_requires_cleanup(harness):
    store, _, _ = harness
    register(store)
    j = store.submit('owner', request())
    a = store.claim('w1', 'boot1')
    assert store.cancel('owner', j['id'])['state'] == 'cancelled'
    store.recover()
    with pytest.raises(WorkloadError, match='fenced'):
        complete(store, a)
    assert store.get('owner', j['id'])['state'] == 'cancelled'
    with pytest.raises(WorkloadError, match='valid'):
        store.heartbeat('w1', 'boot1', a['attempt_id'], a['fence'])
    assert not register(store)['ready']
    assert register(store, cleaned=[a['attempt_id']])['ready']


def test_stale_or_missing_capacity_and_missing_capability_never_grant(harness):
    store, now, _ = harness
    register(store)
    store.submit('owner', request(selector={'signer': 'shipping'}))
    assert store.claim('w1', 'boot1') is None
    store.submit('owner', request('disk', need={'scratch': 1}))
    assert store.claim('w1', 'boot1') is None
    store.submit('owner', request('fits'))
    now[0] += 61
    assert store.claim('w1', 'boot1') is None


def test_admission_vector_admits_a_host_that_could_not_hold_the_execution_cap(harness):
    """A worker whose whole capacity equals `need` can never be admitted, because
    reported headroom is always strictly below configured capacity. Fitting on
    `admit` is what lets such a host serve work it can actually finish."""
    store, _, _ = harness
    store.register('w1', 'host1', 'boot1', dict(
        capacity={'cpu': 6, 'ram': 8}, available={'cpu': 5.8, 'ram': 8},
        labels={'os': 'linux'}, handlers=['test.v1'], ready=True))
    blocked = store.submit('owner', request('blocked', need={'cpu': 6, 'ram': 4}))
    assert store.claim('w1', 'boot1') is None
    assert 'insufficient shared host resources' in store.get('owner', blocked['id'])['reason']
    store.cancel('owner', blocked['id'])
    burstable = store.submit('owner', request('burstable', need={'cpu': 6, 'ram': 4},
                                              admit={'cpu': 2, 'ram': 4}))
    assert store.claim('w1', 'boot1')['job_id'] == burstable['id']


def test_admitted_vectors_sum_within_capacity_while_caps_may_oversubscribe(harness):
    """Requests fit, limits may not. Two burstable jobs whose admit vectors both
    fit are both placed even though their execution caps exceed the host, and the
    result does not depend on which queued job placement considers first."""
    store, _, _ = harness
    register(store, 'a', 'shared', cpu=8, ram=16)
    register(store, 'b', 'shared', cpu=8, ram=16)
    for key in ['burst', 'second']:
        store.submit('owner', request(key, need={'cpu': 8, 'ram': 4}, admit={'cpu': 4, 'ram': 4}))
    granted = [c for c in (store.claim('a', 'boot1'), store.claim('b', 'boot1')) if c]
    assert len(granted) == 2 and granted[0]['job_id'] != granted[1]['job_id']


def test_admission_reservation_still_bounds_a_shared_host(harness):
    """Relaxing the fit does not remove the bound: a third admit vector that no
    longer fits the host's remaining capacity is refused, not oversubscribed."""
    store, _, _ = harness
    register(store, 'a', 'shared', cpu=8, ram=16)
    register(store, 'b', 'shared', cpu=8, ram=16)
    first = store.submit('owner', request('big', need={'cpu': 8, 'ram': 8},
                                          admit={'cpu': 6, 'ram': 8}))
    second = store.submit('owner', request('small', need={'cpu': 8, 'ram': 8},
                                           admit={'cpu': 6, 'ram': 8}))
    granted = [c for c in (store.claim('a', 'boot1'), store.claim('b', 'boot1')) if c]
    assert len(granted) == 1
    refused = second if granted[0]['job_id'] == first['id'] else first
    assert 'insufficient shared host resources' in store.get('owner', refused['id'])['reason']


def test_small_worker_is_not_charged_for_its_siblings_attempts_when_the_host_has_room(harness):
    """2026-10-12 node-f: release workers (8 cores) sat unclaimed 25+ min because e2e attempts on the same
    16-core host reserved 8 cores, and the release worker's own ceiling was reduced by them. The host had 8
    free; a worker's ceiling is spent only by its own attempts."""
    store, _, _ = harness
    register(store, 'big', 'shared', cpu=16, ram=64)
    register(store, 'small', 'shared', cpu=8, ram=64)
    store.submit('owner', request('e2e', need={'cpu': 8, 'ram': 4}))
    assert store.claim('big', 'boot1')
    store.submit('owner', request('release', need={'cpu': 4, 'ram': 4}))
    assert store.claim('small', 'boot1'), 'host has 8 of 16 free; the small worker has no attempt of its own'


def test_absent_admission_vector_keeps_legacy_request_bytes_and_behavior(harness):
    store, _, path = harness
    register(store)
    job = store.submit('owner', request())
    assert 'admit' not in job['spec'], 'legacy request identity stays byte-compatible'
    reopened = WorkloadStore(path, handlers={'test.v1', 'build.v1'}, clock=lambda: 1000.0)
    assert reopened.submit('owner', request())['id'] == job['id']


def test_records_and_retention_exemptions_are_bounded(tmp_path):
    now = [1000.0]
    s = WorkloadStore(tmp_path/'jobs.db', handlers={'test.v1'}, clock=lambda: now[0],
                      limits=Limits(active_jobs=1, terminal_jobs=1, terminal_seconds=10))
    register(s, handlers=['test.v1'])
    kept = s.submit('owner', request('kept', retain=True))
    with pytest.raises(WorkloadError, match='capacity'):
        s.submit('owner', request('overflow'))
    complete(s, s.claim('w1', 'boot1'))
    forgotten = s.submit('owner', request('forget'))
    complete(s, s.claim('w1', 'boot1'))
    now[0] += 11
    s.sweep()
    assert s.get('owner', kept['id'])['state'] == 'succeeded'
    with pytest.raises(WorkloadError, match='not found'):
        s.get('owner', forgotten['id'])
    with pytest.raises(WorkloadError, match='byte limit'):
        s.submit('owner', request('huge', payload={'value': 'x'*65536}))


def test_unconfigured_deletion_preserves_data_but_admission_stays_bounded(tmp_path):
    s = WorkloadStore(tmp_path/'jobs.db', handlers={'test.v1'},
                      limits=Limits(active_jobs=1, terminal_jobs=1, terminal_seconds=None))
    for key in ['a', 'b']:
        j = s.submit('owner', request(key))
        s.cancel('owner', j['id'])
    s.sweep()
    with pytest.raises(WorkloadError, match='capacity'):
        s.submit('owner', request('c'))


@pytest.mark.parametrize('extra', [dict(need={'cpu': -1}), dict(need={'cpu': float('nan')}),
                                  dict(need={'cpu': True}), dict(handler='shell'),
                                  dict(payload=[]), dict(version=2), dict(command='rm -rf /'),
                                  dict(priority=True), dict(priority=1.5), dict(priority=1_000_001),
                                  dict(admit={'cpu': 3}), dict(admit={'gpu': 1}),
                                  dict(admit={'cpu': -1}), dict(admit='2')])
def test_invalid_requests_cannot_become_execution(harness, extra):
    s, _, _ = harness
    data = request()
    data.update(extra)
    with pytest.raises(WorkloadError):
        s.submit('owner', data)


def test_a_small_worker_does_not_shrink_the_host_for_its_larger_peers(harness):
    """A worker's reported availability is already clamped to its own capacity,
    so taking the elementwise MINIMUM across a host conflated "this worker is
    small" with "this host is full".

    Measured on node-a 2026-09-22: a 1 GiB policy-lab worker serving an
    unrelated handler pinned the host's disk figure to 1 GiB on a machine with
    560 GiB free, and every 16 GiB E2E admission was refused as "insufficient
    shared host resources" while three peers on that host each reported
    142-192 GiB. The fleet's E2E gate was unreachable for a day."""
    store, _, _ = harness
    register(store, 'big', 'shared', cpu=8, ram=64, handlers=['test.v1'])
    register(store, 'tiny', 'shared', cpu=2, ram=1, handlers=['build.v1'])
    job = store.submit('owner', request('needs-room', need={'cpu': 4, 'ram': 16}))
    claim = store.claim('big', 'boot1')
    assert claim is not None and claim['job_id'] == job['id'], \
        store.get('owner', job['id'])['reason']


def test_a_job_is_refused_by_the_worker_it_would_run_on_not_only_the_host(harness):
    """The other half of the same change. The old code tested the collapsed host
    figure alone, which was safe only because the minimum happened to include
    the smallest worker. Reading the host's least-clamped view requires checking
    the worker's own room too, or a tiny worker would be handed a huge job."""
    store, _, _ = harness
    register(store, 'big', 'shared', cpu=8, ram=64, handlers=['test.v1'])
    register(store, 'tiny', 'shared', cpu=2, ram=1, handlers=['test.v1'])
    job = store.submit('owner', request('too-big-for-tiny', need={'cpu': 2, 'ram': 32}))
    assert store.claim('tiny', 'boot1') is None, 'tiny must not take a 32 GiB job'
    # No reason assertion here: placement has already targeted the job at `big`,
    # so the job's reason reads as its placement, not as tiny's refusal. What
    # matters is which worker may claim it.
    claim = store.claim('big', 'boot1')
    assert claim is not None and claim['job_id'] == job['id']


def test_reservations_still_bound_a_host_with_mixed_worker_sizes(harness):
    """Reading the least-clamped host view must not remove the double-count
    guard. The guard is the per-host reservation sum, not the minimum, so a
    second job that no longer fits is still refused."""
    store, _, _ = harness
    register(store, 'big', 'shared', cpu=8, ram=64, handlers=['test.v1'])
    register(store, 'also-big', 'shared', cpu=8, ram=64, handlers=['test.v1'])
    register(store, 'tiny', 'shared', cpu=2, ram=1, handlers=['build.v1'])
    first = store.submit('owner', request('first', need={'cpu': 4, 'ram': 48}))
    second = store.submit('owner', request('second', need={'cpu': 4, 'ram': 48}))
    granted = [c for c in (store.claim('big', 'boot1'), store.claim('also-big', 'boot1')) if c]
    assert len(granted) == 1, 'two 48 GiB reservations must not both fit 64 GiB'
    refused = second if granted[0]['job_id'] == first['id'] else first
    assert 'insufficient shared host resources' in store.get('owner', refused['id'])['reason']


def test_a_cleanup_hold_from_a_vanished_worker_stops_charging_its_host(harness):
    """A cleanup hold charges its host until the worker acknowledges it, because
    the attempt's containers may still be running there. A worker that is GONE
    never acknowledges, and nothing else released the hold, so the charge was
    permanent.

    Measured 2026-09-22: node-b-harmony held one for 26 hours with its
    lease 26 hours expired, staying busy and keeping its host short that
    attempt's vector for a day."""
    store, now, _ = harness
    register(store, 'gone', 'shared', cpu=8, ram=64)
    register(store, 'live', 'shared', cpu=8, ram=64)
    held = store.submit('owner', request('held', need={'cpu': 4, 'ram': 48}))
    attempt = store.claim('gone', 'boot1')
    assert attempt['job_id'] == held['id']

    # The lease lapses, fencing the attempt into cleanup, and `gone` never
    # comes back to acknowledge it.
    now[0] += store.limits.lease_seconds + 1
    assert store.get('owner', held['id'])['state'] == 'queued'

    # Still inside the cleanup window: the hold is honoured, so a second large
    # job cannot take the host.
    blocked = store.submit('owner', request('blocked', need={'cpu': 4, 'ram': 48}))
    register(store, 'live', 'shared', cpu=8, ram=64)
    assert store.claim('live', 'boot1') is None, 'the hold must still be charged'

    # Past it, the vanished worker's hold no longer denies the host.
    now[0] += store.limits.cleanup_seconds
    register(store, 'live', 'shared', cpu=8, ram=64)
    claim = store.claim('live', 'boot1')
    assert claim is not None, store.get('owner', blocked['id'])['reason']
    assert claim['job_id'] in (held['id'], blocked['id'])


def test_a_released_hold_is_still_reported_to_the_worker_that_returns(harness):
    """Releasing the RESERVATION must not forget the OBLIGATION. The containers
    are stopped by the worker acting on its cleanup report, so an attempt stays
    in cleanup however long its worker has been away."""
    store, now, _ = harness
    register(store, 'w1', 'host1', 'boot1')
    job = store.submit('owner', request('abandoned'))
    attempt = store.claim('w1', 'boot1')
    assert attempt is not None and attempt['job_id'] == job['id']
    now[0] += store.limits.lease_seconds + 1
    store.get('owner', job['id'])

    now[0] += store.limits.cleanup_seconds * 3
    report = register(store, 'w1', 'host1', 'boot1')
    assert report['cleanup'] == [attempt['attempt_id']], \
        'a returning worker must still be told to clean up'


def attempt_row(path, attempt_id):
    db = sqlite3.connect(path)
    try:
        return db.execute("SELECT state,result FROM attempts WHERE id=?", (attempt_id,)).fetchone()
    finally:
        db.close()


def test_an_abandoned_attempt_and_job_carry_the_terminal_reason(harness):
    """node-c-wsl attempts ended `state='ended', result=NULL` after lease
    expiry: a caller could not tell an abandoned run from a healthy empty one.
    Absence and failure must never look alike."""
    store, now, path = harness
    register(store)
    job = store.submit('owner', request())
    attempt = store.claim('w1', 'boot1')
    assert attempt is not None
    now[0] += store.limits.lease_seconds + 1
    store.sweep()
    requeued = store.get('owner', job['id'])
    assert requeued['reason'] == 'execution lease expired'
    assert requeued['result']['outcome'] == 'infrastructure'
    assert requeued['result']['result']['detail'] == 'execution lease expired'
    register(store, cleaned=[attempt['attempt_id']])
    state, raw = attempt_row(path, attempt['attempt_id'])
    assert state == 'ended' and raw is not None
    assert json.loads(raw)['result']['detail'] == 'execution lease expired'


def test_the_cleanup_flip_cannot_end_an_attempt_without_a_result(harness):
    """Structural backstop for cleanup paths not written yet: whatever moved an
    attempt to cleanup, the row may never end state='ended', result=NULL."""
    store, now, path = harness
    register(store)
    store.submit('owner', request())
    attempt = store.claim('w1', 'boot1')
    assert attempt is not None
    db = sqlite3.connect(path)
    db.execute("UPDATE attempts SET state='cleanup',result=NULL WHERE id=?", (attempt['attempt_id'],))
    db.commit()
    db.close()
    register(store, cleaned=[attempt['attempt_id']])
    state, raw = attempt_row(path, attempt['attempt_id'])
    assert state == 'ended' and raw is not None
    assert json.loads(raw)['result']['detail'] == 'cleanup ended without a worker result'


def test_a_cancelled_attempt_and_job_carry_the_terminal_reason(harness):
    store, now, path = harness
    register(store)
    job = store.submit('owner', request())
    attempt = store.claim('w1', 'boot1')
    assert attempt is not None
    cancelled = store.cancel('owner', job['id'])
    assert cancelled['state'] == 'cancelled'
    assert cancelled['result']['result']['detail'] == 'cancelled by owner'
    state, raw = attempt_row(path, attempt['attempt_id'])
    assert state == 'cleanup' and raw is not None
    register(store, cleaned=[attempt['attempt_id']])
    state, raw = attempt_row(path, attempt['attempt_id'])
    assert state == 'ended' and json.loads(raw)['result']['detail'] == 'cancelled by owner'


def infra(store, a, error='URLError'):
    return store.complete(a['worker'], a['boot'], a['attempt_id'], a['fence'], input_digest='a'*64,
                          outcome='infrastructure', result={'error': error, 'exit_code': 75})


def test_infrastructure_retry_avoids_the_failed_worker_while_another_can_run_it(harness):
    store, now, _ = harness
    register(store, 'w1', 'host1')
    register(store, 'w2', 'host2')
    job = store.submit('owner', request())
    a = store.claim('w1', 'boot1')
    blocker = store.submit('owner', request('blocker'))
    held = store.claim('w2', 'boot1')  # w2 is momentarily busy, not ineligible
    assert held['job_id'] == blocker['id']
    done = infra(store, a)
    sig = done['failure_signature']
    assert sig and sig.startswith('URLError-')
    assert store.claim('w1', 'boot1') is None, 'the failed worker must not get the retry back'
    reason = store.get('owner', job['id'])['reason']
    assert f'avoiding w1: same failure signature {sig} on attempt 1' in reason
    complete(store, held)
    b = store.claim('w2', 'boot1')
    assert b and b['job_id'] == job['id'] and b['fence'] == 2


def test_avoidance_expires_so_a_recovered_worker_is_used_again(harness):
    store, now, _ = harness
    register(store, 'w1', 'host1', handlers=['test.v1'])
    register(store, 'w2', 'host2')
    job = store.submit('owner', request())
    a = store.claim('w1', 'boot1')
    blocker = store.submit('owner', request('blocker', handler='build.v1'))
    assert store.claim('w2', 'boot1')['job_id'] == blocker['id']
    infra(store, a)
    assert store.claim('w1', 'boot1') is None
    now[0] += 1801  # past the cooldown; w2 still holds its unfinished attempt
    register(store, 'w1', 'host1', handlers=['test.v1'])
    register(store, 'w2', 'host2')
    assert store.claim('w1', 'boot1')['job_id'] == job['id']


def test_infrastructure_retry_returns_to_the_same_worker_when_no_other_can_run_it(harness):
    store, _, _ = harness
    register(store, 'w1', 'host1', handlers=['test.v1'])
    register(store, 'w2', 'host2', handlers=['build.v1'])  # cannot run test.v1
    register(store, 'w3', 'host3', cpu=1, ram=1)  # too small for the job, ever
    store.submit('owner', request())
    infra(store, store.claim('w1', 'boot1'))
    again = store.claim('w1', 'boot1')
    assert again and again['fence'] == 2


def test_avoid_labels_carry_the_rule_across_a_new_job(harness):
    store, _, _ = harness
    register(store, 'w1', 'host1', handlers=['test.v1'])
    register(store, 'w2', 'host2')
    store.submit('owner', request(labels={'harmony.avoid.worker': 'w1',
                                          'harmony.avoid.signature': 'URLError-deadbeef'}))
    assert store.claim('w1', 'boot1') is None
    assert store.claim('w2', 'boot1')['fence'] == 1


def test_withdraw_ends_only_a_job_no_worker_attempted(harness):
    store, _, _ = harness
    register(store)
    queued = store.submit('owner', request('never-claimed'))
    withdrawn = store.withdraw('owner', queued['id'])
    assert withdrawn['state'] == 'cancelled'
    assert withdrawn['result']['result']['detail'] == 'withdrawn by owner before any attempt'
    assert store.claim('w1', 'boot1') is None, 'a withdrawn job is never placed'

    running = store.submit('owner', request('claimed'))
    a = store.claim('w1', 'boot1')
    assert store.withdraw('owner', running['id'])['state'] == 'running', 'an attempted job is left alone'
    store.heartbeat('w1', 'boot1', a['attempt_id'], a['fence'])
    assert register(store)['ready'], 'withdraw never puts the worker in cleanup'

    complete(store, a, outcome='infrastructure')
    retried = store.get('owner', running['id'])
    assert retried['state'] == 'queued' and retried['attempts'], 'premise: an infrastructure retry is queued again'
    assert store.withdraw('owner', running['id'])['state'] == 'queued', 'a job with a prior attempt is not withdrawn'
    with pytest.raises(WorkloadError, match='not found'):
        store.withdraw('someone-else', running['id'])


def test_withdraw_and_claim_race_has_exactly_one_winner(tmp_path):
    import threading
    for round_ in range(20):
        store = WorkloadStore(tmp_path / f'race-{round_}.db', handlers={'test.v1', 'build.v1'})
        register(store)
        job = store.submit('owner', request(f'race-{round_}'))
        barrier = threading.Barrier(2)
        out = {}

        def claim():
            barrier.wait(); out['claim'] = store.claim('w1', 'boot1')

        def withdraw():
            barrier.wait(); out['withdraw'] = store.withdraw('owner', job['id'])

        threads = [threading.Thread(target=claim), threading.Thread(target=withdraw)]
        for t in threads: t.start()
        for t in threads: t.join()
        final = store.get('owner', job['id'])
        if final['state'] == 'cancelled':
            assert out['claim'] is None and not final['attempts'], 'a withdrawn job was also handed to a worker'
        else:
            assert final['state'] == 'running' and out['claim'] is not None
            assert out['withdraw']['state'] == 'running'


def test_starved_big_job_holds_its_host_against_later_higher_priority_small_jobs(harness):
    """2026-10-09: 16 GiB release builds sat unclaimed for 50 minutes while idle release workers shared a host
    with a stream of small priority-500000 e2e jobs. A job queued past starvation_seconds now outranks priority
    and holds what it is short of, so the next job that fits does not take the room freed for it."""
    _, now, path = harness
    store = WorkloadStore(path, handlers={'test.v1', 'build.v1'}, clock=lambda: now[0],
                          limits=Limits(lease_seconds=5000))
    for name in 'abc':
        register(store, name, 'shared', cpu=8, ram=16)
    small = store.submit('owner', request('small', need={'cpu': 4, 'ram': 4}))
    running = store.claim('a', 'boot1')
    assert running['job_id'] == small['id']
    big = store.submit('owner', request('big', need={'cpu': 8, 'ram': 8}))
    assert store.claim('b', 'boot1') is None
    now[0] += store.limits.starvation_seconds + 1
    for name in 'abc':  # workers stay fresh
        register(store, name, 'shared', cpu=8, ram=16)
    urgent = store.submit('owner', request('urgent', need={'cpu': 4, 'ram': 4}, priority=500000))
    assert store.claim('b', 'boot1') is None, 'room freed for the starved job must not go to a later small one'
    assert store.get('owner', urgent['id'])['state'] == 'queued'
    complete(store, running)
    register(store, 'a', 'shared', cpu=8, ram=16, cleaned=[running['attempt_id']])
    claimed = [c for c in (store.claim(n, 'boot1') for n in 'abc') if c]
    assert [c['job_id'] for c in claimed] == [big['id']]


def test_starved_release_job_hold_binds_roomier_peer_workers_on_the_same_host(harness):
    """2026-10-11: a 4-CPU Android build, aged 24 minutes, sat behind e2e jobs on node-f. The release workers
    are capped at 8 CPU while the e2e workers on the same host report 16, and host_free is the roomiest
    observation, so the hold (4) came off the e2e view (16-6=10 -> 6) and left room for one more e2e job each
    time one finished. The hold must come off what the starved job's own worker sees."""
    _, now, path = harness
    store = WorkloadStore(path, handlers={'test.v1', 'build.v1'}, clock=lambda: now[0],
                          limits=Limits(lease_seconds=5000))
    def roster(cleaned=None):
        for name in ('r1', 'r2'):
            register(store, name, 'shared', cpu=8, ram=16, handlers=['build.v1'])
        for name in ('e1', 'e2', 'e3', 'e4', 'e5', 'e6'):
            register(store, name, 'shared', cpu=16, ram=16, handlers=['test.v1'],
                     cleaned=(cleaned or {}).get(name, ()))
    roster()
    running = []
    for i, name in enumerate(('e1', 'e2', 'e3', 'e4')):
        store.submit('owner', request(f'run{i}', need={'cpu': 4, 'ram': 1}))
        running.append(store.claim(name, 'boot1'))
    android = store.submit('owner', request('android', handler='build.v1', need={'cpu': 6, 'ram': 1}))
    assert store.claim('r1', 'boot1') is None
    now[0] += store.limits.starvation_seconds + 1
    roster()
    def finish(attempt):
        complete(store, attempt)
        roster(cleaned={attempt['worker']: [attempt['attempt_id']]})
    young = store.submit('owner', request('young', need={'cpu': 2, 'ram': 1}, priority=500000))
    finish(running[0])  # 12 of 16 used: 4 free, the 6-core Android build still does not fit
    assert store.claim('e5', 'boot1') is None, 'room freed for the starved build must not go to a young e2e job'
    assert store.get('owner', young['id'])['state'] == 'queued'
    finish(running[1])  # 8 of 16 used: now it fits
    claimed = [c for c in (store.claim(n, 'boot1') for n in ('r1', 'r2', 'e5', 'e6')) if c]
    assert [c['job_id'] for c in claimed] == [android['id']]


def _release_vs_e2e_store(harness, **limits):
    _, now, path = harness
    store = WorkloadStore(path, handlers={'test.v1', 'build.v1'}, clock=lambda: now[0],
                          limits=Limits(lease_seconds=5000, handler_priority={'build.v1': 1000}, **limits))
    def roster(cleaned=None):
        register(store, 'r1', 'shared', cpu=8, ram=32, handlers=['build.v1'])
        for name in ('e1', 'e2', 'e3'):
            register(store, name, 'shared', cpu=8, ram=32, handlers=['test.v1'],
                     cleaned=(cleaned or {}).get(name, ()))
    roster()
    return store, roster


def test_waiting_release_job_reserves_host_room_against_lower_priority_e2e_jobs(harness):
    """2026-10-11: release builds (daemon.linux 16 GiB, windows-gnu 8 GiB) waited 38 minutes on node-f because
    e2e jobs took every bit of room as attempts finished. A handler class declared in limits.handler_priority
    now outranks the queue and, while the job waits for resources, holds them against strictly lower classes."""
    store, roster = _release_vs_e2e_store(harness)
    big = store.submit('owner', request('e2e-big', need={'cpu': 1, 'ram': 16}))
    mid = store.submit('owner', request('e2e-mid', need={'cpu': 1, 'ram': 8}))
    first, second = store.claim('e1', 'boot1'), store.claim('e2', 'boot1')
    assert {first['job_id'], second['job_id']} == {big['id'], mid['id']}  # 24 of 32 in use, 8 free
    release = store.submit('owner', request('release', handler='build.v1', need={'cpu': 1, 'ram': 16}))
    young = store.submit('owner', request('e2e-young', need={'cpu': 1, 'ram': 8}))
    assert store.claim('r1', 'boot1') is None, 'premise: 8 free cannot hold the 16 the release build admits'
    assert store.claim('e3', 'boot1') is None, 'the 8 free belongs to the waiting release build, not the young e2e job'
    assert store.get('owner', young['id'])['state'] == 'queued'
    blockers = store.get('owner', young['id'])['placement']['blockers']
    held = [b for b in blockers if b['worker'] == 'e3']
    assert [b['code'] for b in held] == ['held_for_higher_priority']
    assert release['id'][:8] in held[0]['detail']
    assert {b['code'] for b in store.get('owner', release['id'])['placement']['blockers']
            if b['worker'] == 'r1'} == {'resources_insufficient'}, 'the held job itself reports plain resources'
    complete(store, first if first['job_id'] == big['id'] else second)  # frees 16: 24 free
    roster(cleaned={'e1': [first['attempt_id']], 'e2': [second['attempt_id']]})
    assert store.claim('r1', 'boot1')['job_id'] == release['id'], 'the release build is placed ahead of the e2e queue'
    assert store.get('owner', young['id'])['state'] == 'running', 'the 8 left after the release build is charged fits it'


def test_lower_priority_job_that_fits_beside_a_held_release_job_still_starts(harness):
    """The hold charges only what the waiting job would take: a lower job asking for a dimension the held job
    is not short of (or enough of it) is not delayed. Running attempts are never preempted."""
    store, roster = _release_vs_e2e_store(harness)
    running = store.submit('owner', request('running', need={'cpu': 6, 'ram': 4}))
    attempt = store.claim('e1', 'boot1')
    release = store.submit('owner', request('release', handler='build.v1', need={'cpu': 4, 'ram': 1}))
    ram_only = store.submit('owner', request('ram-only', need={'ram': 4}))
    cpu_job = store.submit('owner', request('cpu-job', need={'cpu': 1}))
    assert store.claim('r1', 'boot1') is None  # 2 cpu free < 4: the release build waits
    assert store.claim('e2', 'boot1')['job_id'] == ram_only['id'], 'fits beside the hold'
    assert store.claim('e3', 'boot1') is None, 'cpu is what the release build waits for'
    assert store.get('owner', cpu_job['id'])['state'] == 'queued'
    assert store.get('owner', running['id'])['state'] == 'running' and attempt['job_id'] == running['id']


def test_equal_priority_jobs_are_not_bound_by_each_others_holds(harness):
    """Within one class the old behaviour stays: a small job may pass a large one that is still young."""
    store, roster = _release_vs_e2e_store(harness)
    store.submit('owner', request('running', need={'cpu': 6, 'ram': 4}))
    store.claim('e1', 'boot1')
    store.submit('owner', request('big-build', handler='build.v1', need={'cpu': 4, 'ram': 1}))
    small = store.submit('owner', request('small-build', handler='build.v1', need={'cpu': 2, 'ram': 1}))
    assert store.claim('r1', 'boot1')['job_id'] == small['id']


def test_starved_job_whose_worker_observes_no_free_cpu_does_not_block_its_hosts_other_workers(harness):
    """2026-10-13, node-a: an attune job aged past starvation_seconds because its worker's default
    loadavg cpu signal reported 0 available (load 65 on 6 cores). Its hold was charged as
    min(host_free, that worker's observed 0) - 1 = -1 cpu for the WHOLE host, so the idle release stager was
    refused 'insufficient shared host resources' and release trains stalled. A hold is charged from the
    worker's ceiling; a worker that observes no free cpu must not zero the host."""
    _, now, path = harness
    store = WorkloadStore(path, handlers={'test.v1', 'build.v1'}, clock=lambda: now[0],
                          limits=Limits(lease_seconds=5000))
    def roster():
        store.register('loaded', 'shared', 'boot1', dict(
            capacity={'cpu': 2, 'ram': 8}, available={'cpu': 0, 'ram': 8},
            labels={'os': 'linux'}, handlers=['test.v1'], ready=True), cleaned=())
        register(store, 'stager', 'shared', cpu=6, ram=16, handlers=['build.v1'])
    roster()
    store.submit('owner', request('starved', need={'cpu': 1, 'ram': 1}))
    assert store.claim('loaded', 'boot1') is None
    now[0] += store.limits.starvation_seconds + 1
    roster()
    stage = store.submit('owner', request('stage', handler='build.v1', need={'cpu': 1, 'ram': 1}, priority=1000))
    claimed = store.claim('stager', 'boot1')
    assert claimed and claimed['job_id'] == stage['id']


def test_starved_jobs_do_not_stack_their_holds_against_a_later_job_that_fits_one(harness):
    """2026-10-13, node-f: ~15 jobs starved on CPU each charged their memory claim as a hold, 42 GiB together on a
    64 GiB host, so two fresh 2.5 GiB release builds were refused 'insufficient host memory' with 50 GiB free. One
    starved holder per host per round: the rest queue behind it."""
    _, now, path = harness
    store = WorkloadStore(path, handlers={'test.v1', 'build.v1'}, clock=lambda: now[0],
                          limits=Limits(lease_seconds=5000))
    for name in 'abc':
        register(store, name, 'shared', cpu=8, ram=16)
    running = store.submit('owner', request('running', need={'cpu': 2, 'ram': 2}))
    assert store.claim('a', 'boot1')['job_id'] == running['id']
    for name in ('s1', 's2'):  # short of cpu (6 free < 7), so each would hold 6 ram
        store.submit('owner', request(name, need={'cpu': 7, 'ram': 6}))
    assert store.claim('b', 'boot1') is None
    now[0] += store.limits.starvation_seconds + 1
    for name in 'abc':
        register(store, name, 'shared', cpu=8, ram=16)
    fresh = store.submit('owner', request('fresh', need={'ram': 4}))
    claimed = store.claim('b', 'boot1')
    assert claimed and claimed['job_id'] == fresh['id']


def test_starved_job_holds_only_the_host_closest_to_fitting_it(harness):
    """A starved job runs on ONE host, yet the hold was charged on every host that refused it only for lack of free
    resources, so a fleet with two serving hosts froze both for it. It holds the host nearest to fitting (smallest
    shortfall); the other host keeps serving younger work, and a second starved job can hold that one."""
    _, now, path = harness
    store = WorkloadStore(path, handlers={'test.v1', 'build.v1'}, clock=lambda: now[0],
                          limits=Limits(lease_seconds=5000))
    def roster():
        for host, tag in (('h1', '1'), ('h2', '2')):
            register(store, 'b' + tag, host, cpu=8, ram=16, handlers=['build.v1'])
            register(store, 'e' + tag, host, cpu=8, ram=16, handlers=['test.v1'])
            register(store, 'f' + tag, host, cpu=8, ram=16, handlers=['test.v1'])
    roster()
    store.submit('owner', request('run1', need={'cpu': 4, 'ram': 1}))
    assert store.claim('e1', 'boot1')  # h1: 4 free
    store.submit('owner', request('run2', need={'cpu': 2, 'ram': 1}))
    assert store.claim('e2', 'boot1')  # h2: 6 free, the closer one
    big = store.submit('owner', request('big', handler='build.v1', need={'cpu': 8, 'ram': 1}))
    assert store.claim('b1', 'boot1') is None
    now[0] += store.limits.starvation_seconds + 1
    roster()
    young = store.submit('owner', request('young', need={'cpu': 2, 'ram': 1}, priority=500000))
    claimed = store.claim('f1', 'boot1')
    assert claimed and claimed['job_id'] == young['id'], 'h1 is not the host being held for the starved job'
    assert store.get('owner', big['id'])['state'] == 'queued'
    assert store.claim('f2', 'boot1') is None, 'h2, the closest host, stays held for the starved job'


def register_as(store, worker, host, boot='boot1', *, transient=False, cleaned=()):
    return store.register(worker, host, boot, dict(
        capacity={'cpu': 4, 'ram': 8}, available={'cpu': 4, 'ram': 8},
        labels={'os': 'linux', **({'transient': 'true'} if transient else {})},
        handlers=['test.v1'], ready=True), cleaned=cleaned)


def lose(store, now, worker, host, *, transient, how='offline', cycle=0):
    """One claim that ends because the machine went away, then its return."""
    a = store.claim(worker, 'boot%d' % cycle)
    assert a, 'the returning worker takes the job again'
    if how == 'offline':  # asleep: its lease lapses, then the same process returns and reports the stop
        now[0] += 1000
        store.sweep()
    register_as(store, worker, host, 'boot%d' % (cycle+1), transient=transient)
    register_as(store, worker, host, 'boot%d' % (cycle+1), transient=transient, cleaned=[a['attempt_id']])
    return a


@pytest.mark.parametrize('how', ['offline', 'reboot'])
def test_a_transient_worker_going_away_does_not_spend_the_jobs_attempts(harness, how):
    store, now, _ = harness
    register_as(store, 'laptop', 'lap', 'boot0', transient=True)
    job = store.submit('owner', request())
    for cycle in range(4):
        lose(store, now, 'laptop', 'lap', transient=True, how=how, cycle=cycle)
        seen = store.get('owner', job['id'])
        assert seen['state'] == 'queued', cycle
        assert 'transient worker laptop went away' in seen['reason']
    a = store.claim('laptop', 'boot4')
    assert a['fence'] == 5
    assert complete(store, a)['state'] == 'succeeded'


def test_transient_losses_leave_the_ordinary_attempt_budget_untouched(harness):
    store, now, _ = harness
    register_as(store, 'laptop', 'lap', 'boot0', transient=True)
    store.submit('owner', request())
    lose(store, now, 'laptop', 'lap', transient=True)
    assert infra(store, store.claim('laptop', 'boot1'))['state'] == 'queued'
    lose(store, now, 'laptop', 'lap', transient=True, cycle=1)
    assert infra(store, store.claim('laptop', 'boot2'))['state'] == 'failed', 'a reported fault still spends one'


def test_transient_losses_are_bounded(harness):
    _, now, path = harness
    store = WorkloadStore(path, handlers={'test.v1'}, clock=lambda: now[0], limits=Limits(transient_losses=2))
    register_as(store, 'laptop', 'lap', 'boot0', transient=True)
    job = store.submit('owner', request())
    states = []
    for cycle in range(4):
        lose(store, now, 'laptop', 'lap', transient=True, cycle=cycle)
        states.append(store.get('owner', job['id'])['state'])
    assert states == ['queued', 'queued', 'queued', 'failed']


def test_losing_an_ordinary_worker_still_spends_an_attempt(harness):
    store, now, _ = harness
    register_as(store, 'w1', 'host1', 'boot0')
    job = store.submit('owner', request())
    lose(store, now, 'w1', 'host1', transient=False)
    lose(store, now, 'w1', 'host1', transient=False, cycle=1)
    assert store.get('owner', job['id'])['state'] == 'failed'


def test_a_lost_transient_job_moves_to_another_worker(harness):
    store, now, _ = harness
    register_as(store, 'laptop', 'lap', transient=True)
    job = store.submit('owner', request())
    late = store.claim('laptop', 'boot1')
    now[0] += 1000
    register_as(store, 'w2', 'host2')
    b = store.claim('w2', 'boot1')
    assert b['job_id'] == job['id'] and b['fence'] == 2
    try:  # the laptop wakes and reports the attempt it no longer owns
        complete(store, late)
    except WorkloadError:
        pass
    assert store.get('owner', job['id'])['state'] == 'running'
    assert complete(store, b)['state'] == 'succeeded'
