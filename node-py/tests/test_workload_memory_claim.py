"""Admission-time memory claim consistency across placement, assignment and host ledger."""
from livestack_node.host_ledger import HostLedger
from livestack_node.workloads.store import WorkloadStore
from livestack_node.workloads.worker import WorkloadWorker, _ledger_memory_claim

GIB = 1024**3
ATTEMPT = 'a' * 32


def test_ledger_memory_claim_uses_assigned_claim_and_falls_back_to_need():
    need = {'memory_bytes': 16 * GIB}
    assert _ledger_memory_claim({'memory_claim': 3 * GIB}, need) == 3 * GIB
    assert _ledger_memory_claim({'memory_claim': None}, need) == 16 * GIB
    assert _ledger_memory_claim({}, need) == 16 * GIB


def test_host_ledger_outstanding_charges_admitted_claim_not_cgroup_cap(tmp_path):
    """16 GiB cgroup cap, 3 GiB admitted claim, 1 GiB current: outstanding is 2 GiB, not 15."""
    assignment = {'memory_claim': 3 * GIB}
    need = {'memory_bytes': 16 * GIB}

    class _W:
        LEDGER_TTL_S = WorkloadWorker.LEDGER_TTL_S
        host_ledger = HostLedger(tmp_path / 'ledger')
        config = {'worker': 'zz-joe-e2e-1'}
        _ledger_attempt = (ATTEMPT, _ledger_memory_claim(assignment, need))

    w = _W()
    WorkloadWorker._ledger_refresh(w)
    outstanding = w.host_ledger.attempt_outstanding_bytes({ATTEMPT: 1 * GIB})
    assert outstanding == 2 * GIB


def _report():
    return {
        'capacity': {'cpu': 16, 'memory_bytes': 64 * GIB},
        'available': {'cpu': 16, 'memory_bytes': 64 * GIB},
        'labels': {'os': 'linux'},
        'handlers': ['test.v1'],
        'ready': True,
        'host': {
            'memory_total_bytes': 64 * GIB,
            'memory_available_bytes': 40 * GIB,
            'memory_reserve_bytes': GIB,
            'attempts': {},
            'services': {},
            'psi': {'memory': None, 'io': None, 'cpu': None},
            'swap_in_bytes_per_second': 0,
        },
    }


def test_assignment_carries_persisted_memory_claim_and_legacy_null_is_safe(tmp_path):
    now = [1000.0]
    store = WorkloadStore(tmp_path / 'authority.db', handlers={'test.v1'}, clock=lambda: now[0])
    store.register('w1', 'h1', 'boot1', _report())
    store.submit('owner', dict(version=1, key='job-one', handler='test.v1',
                               input_digest='a' * 64,
                               need={'cpu': 1, 'memory_bytes': 10 * GIB}))
    a = store.claim('w1', 'boot1')
    assert a is not None and 'memory_claim' in a
    assert a['memory_claim'] == 10 * GIB

    # Idempotent poll returns the same persisted claim even after learned history changes.
    with store.transaction() as db:
        row = db.execute('SELECT memory_claim FROM attempts WHERE id=?', (a['attempt_id'],)).fetchone()
        assert row['memory_claim'] == a['memory_claim']
        db.execute('UPDATE attempts SET memory_claim=NULL WHERE id=?', (a['attempt_id'],))

    polled = store.claim('w1', 'boot1')
    assert polled['memory_claim'] is None
    assert _ledger_memory_claim(polled, {'memory_bytes': 10 * GIB}) == 10 * GIB

    # A legacy running row with NULL memory_claim does not break placement's pending loop.
    store.register('w2', 'h2', 'boot2', _report())
    store.submit('owner', dict(version=1, key='job-two', handler='test.v1',
                               input_digest='a' * 64,
                               need={'cpu': 1, 'memory_bytes': 8 * GIB}))
    b = store.claim('w2', 'boot2')
    assert b is not None and b['memory_claim'] is not None
