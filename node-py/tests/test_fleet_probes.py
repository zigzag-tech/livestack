"""Real facade connections and membership transitions on loopback only."""
import json
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from livestack_node.hostbroker import HostBroker, RestPeer
from livestack_node.membership import MembershipPolicy


@pytest.fixture
def facades():
    data = SimpleNamespace(
        cold=set(), reserved=set(), embedding=set(), language=set(), unready=set(), descriptors={}, stalled=set(), failed=set(), nodes={}, reads=Counter(), high=0, live=0,
        fast=threading.Event(), pending=threading.Event(), arrived=threading.Event(), release=threading.Event(),
        lock=threading.Lock(),
    )

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if not self.path.endswith(('/livestack/residence', '/livestack/capability')):
                self.send_error(404)
                return
            n = int(self.path.split('/')[1])
            with data.lock:
                data.reads[n] += 1
                data.live += 1
                data.high = max(data.high, data.live)
                if data.live >= 6:
                    data.arrived.set()
            try:
                if n in data.stalled:
                    data.pending.set()
                    if not data.release.wait(4):
                        self.send_error(504)
                        return
                if n in data.failed:
                    self.send_error(503)
                    return
                node = str(data.nodes.get(n, n))
                reply = dict(
                    kind='embed' if n in data.embedding else 'llm',
                    **({'device_busy': 'device_reserved'} if n in data.reserved else {}),
                    ready=n not in data.unready, detail='available', host_id='host-' + node, device_id='gpu-' + node, node_id='node-' + node,
                    units=[dict(kind='model-' + node, residency=2, busy=False, resident=n not in data.cold,
                                attributes=({'class': 'embed', 'model': 'test-vectors'}
                                            if n in data.embedding else
                                            {'class': 'llm'} if n in data.language else {}),
                                footprint={'vram_bytes': 1024})],
                )
                if self.path.endswith('/capability'):
                    reply.update(data.descriptors.get(n, {}))
                encoded = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)
                if n == 1 and self.path.endswith('/capability'):
                    data.fast.set()
            finally:
                with data.lock:
                    data.live -= 1

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        data.peers = [RestPeer(f'http://127.0.0.1:{server.server_port}/{n:02d}/livestack')
                      for n in range(14)]
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .05})
        thread.start()
        try:
            yield data
        finally:
            data.release.set()
            server.shutdown()
            thread.join(timeout=3)
            assert not thread.is_alive()


def test_slow_first_server_does_not_age_a_healthy_server_out_of_routing(facades):
    a, b = facades.peers[:2]
    now = [0.0]
    renewed = threading.Event()
    broker = HostBroker(peers=[a, b], dispatch=False, clock=lambda: now[0],
                        log=lambda s: renewed.set() if b.base in s and 'is back' in s else None,
                        membership=MembershipPolicy(suspect_after_s=60, mia_after_s=900))
    broker.snapshot()
    now[0] += 61
    broker.roster.tick()
    assert broker.roster.state_of(b.base) == 'suspect'
    facades.stalled.add(0)
    with ThreadPoolExecutor(1) as worker:
        snap = worker.submit(broker.snapshot)
        try:
            assert facades.pending.wait(2)
            assert renewed.wait(1.2), 'healthy model still queued behind a stalled residence read'
            assert broker.roster.state_of(b.base) == 'fresh'
            assert broker.roster.state_of(a.base) == 'suspect'
            assert not snap.done()
        finally:
            facades.release.set()
        world = snap.result(timeout=3)
    assert [p.kind for p in world.placements] == ['model-0', 'model-1']
    assert facades.reads == {0: 2, 1: 2}


def test_canonical_order_and_concurrency_bound(facades):
    facades.stalled.update(range(14))
    broker = HostBroker(peers=facades.peers[::-1], dispatch=False)
    with ThreadPoolExecutor(1) as worker:
        snap = worker.submit(broker.snapshot)
        try:
            assert facades.arrived.wait(2), 'a slow first server blocked independent observations'
        finally:
            facades.release.set()
        world = snap.result(timeout=5)
    assert facades.high == 6
    assert facades.reads == {i: 1 for i in range(14)}
    assert [p.kind for p in world.placements] == ['model-' + str(i) for i in range(14)]


def test_failure_preserves_backoff_and_remembered_residence_without_certifying_life(facades):
    first, alias, healthy = facades.peers[:3]
    facades.nodes[1] = 0
    now = [0.0]
    broker = HostBroker(peers=[first, alias, healthy], dispatch=False, clock=lambda: now[0],
                        membership=MembershipPolicy(suspect_after_s=60, mia_after_s=900))
    assert len(broker.snapshot().placements) == 2
    facades.failed.add(0)
    now[0] += 61
    world = broker.snapshot()
    assert facades.reads == {0: 2, 1: 1, 2: 2}
    assert broker.roster.state_of(first.base) == 'suspect'
    assert broker.roster.state_of(healthy.base) == 'fresh'
    assert broker.peer_alias[alias.base] == first.base
    assert [p.kind for p in world.placements] == ['model-0', 'model-2']
    assert '503' in broker._last_probe_error[first.base]
    now[0] += 1
    broker.snapshot()
    assert facades.reads == {0: 2, 1: 1, 2: 3}
    now[0] += 31
    facades.failed.clear()
    broker.snapshot()
    assert broker.roster.state_of(first.base) == 'fresh'
    assert facades.reads == {0: 3, 1: 1, 2: 4}


def test_dispatching_broker_does_not_overlap_residence_reads(facades):
    facades.stalled.add(0)
    broker = HostBroker(peers=facades.peers[:4], dispatch=True)
    with ThreadPoolExecutor(1) as worker:
        snap = worker.submit(broker.snapshot)
        try:
            assert facades.pending.wait(2)
            assert not facades.arrived.wait(.1)
            assert facades.reads == {0: 1}
        finally:
            facades.release.set()
        assert len(snap.result(timeout=4).placements) == 4
    assert facades.high == 1


def test_an_inflight_observation_cannot_certify_a_replacement_registration(facades):
    old = facades.peers[0]
    now = [0.]
    broker = HostBroker(peers=[old], dispatch=False, clock=lambda: now[0],
                        membership=MembershipPolicy(suspect_after_s=60, mia_after_s=90,
                                                    prune_after_s=120, prune_seeds=True))
    facades.stalled.add(0)
    with ThreadPoolExecutor(1) as worker:
        snap = worker.submit(broker.snapshot)
        try:
            assert facades.pending.wait(2)
            now[0] = 121
            assert broker.prune_absent() == [old.base]
            broker.register_url(old.base, RestPeer)
            now[0] += 61
        finally:
            facades.release.set()
        assert not snap.result(timeout=3).placements
    assert broker.roster.state_of(old.base) == 'suspect'
    assert old.base not in broker._last_good and old.base not in broker.probe_ms
    assert len(broker.snapshot().placements) == 1
    assert broker.roster.state_of(old.base) == 'fresh'


def test_observers_share_the_same_limit_and_preserve_read_order(facades):
    facades.stalled.update(range(14))
    broker = HostBroker(peers=facades.peers, dispatch=False)
    with ThreadPoolExecutor(2) as worker:
        first = worker.submit(broker.snapshot)
        try:
            assert facades.arrived.wait(2)
            second = worker.submit(broker.snapshot)
            with pytest.raises(TimeoutError):
                second.result(timeout=.15)
            assert sum(facades.reads.values()) == 6
        finally:
            facades.release.set()
        assert first.result(timeout=4).placements == second.result(timeout=4).placements
    assert facades.high == 6
    assert facades.reads == {i: 2 for i in range(14)}
    assert not [t for t in threading.enumerate() if t.name.startswith("fleet-read")]


def test_a_batch_completion_cannot_move_the_time_of_an_earlier_proof(facades):
    slow, fast = facades.peers[:2]
    now = [0.]
    ready = threading.Event()
    broker = HostBroker(peers=[slow, fast], dispatch=False, clock=lambda: now[0],
                        membership=MembershipPolicy(suspect_after_s=60, mia_after_s=180),
                        log=lambda msg: ready.set() if fast.base in msg and 'is back' in msg else None)
    now[0] = 65
    broker.roster.tick()
    facades.stalled.add(0)
    with ThreadPoolExecutor(1) as worker:
        snap = worker.submit(broker.snapshot)
        try:
            assert facades.pending.wait(2)
            assert ready.wait(1.2)
            now[0] += 61
        finally:
            facades.release.set()
        snap.result(timeout=3)
    assert broker.roster.state_of(fast.base) == 'suspect'
    assert broker.roster.state_of(slow.base) == 'fresh'


def readiness(view):
    return {node['peer']: node for host in view['hosts'].values() for node in host['nodes']}


@pytest.mark.parametrize('gap', ['capability_pending', 'capability_failed', 'capability_unavailable'])
def test_lease_evidence_gap_is_not_cold_admission(facades, monkeypatch, gap):
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'examples' / 'harmony-llm'))
    from fleet_route import choose

    peer = facades.peers[0]
    facades.language.add(0)
    facades.unready.add(0)
    facades.cold.add(0)
    facades.reserved.add(0)
    broker = HostBroker(peers=[peer], dispatch=False)
    # An announced facade's service kind survives a descriptor failure.
    broker.roster.register(peer.base, host_id='host-0', kinds=['llm'])
    broker.capability_ttl_s = 15
    broker.snapshot()

    def route(view):
        row = readiness(view)[peer.base]
        assert row['state'] == 'fresh'
        assert not row['units'][0]['resident']
        return choose(view, {'class': 'llm'}, [], 'http://router')

    target, record = route(broker.fleet_view())
    assert target is None and 'device_reserved' in record['filtered'][0]['reason']
    broker._capability_at[peer.base] -= 16
    facades.reads.clear()
    if gap == 'capability_pending':
        facades.stalled.add(0)
        with ThreadPoolExecutor(1) as worker:
            refresh = worker.submit(broker.fleet_view)
            try:
                assert facades.pending.wait(2)
                unverified = broker.fleet_view()
            finally:
                facades.release.set()
            assert route(refresh.result(timeout=3))[0] is None
    elif gap == 'capability_failed':
        facades.failed.add(0)
        unverified = broker.fleet_view()
        facades.failed.remove(0)
    else:
        # An observation can disappear between a timestamp read and a cache lookup.
        broker._capability_at[peer.base] += 16
        del broker._capabilities[peer.base]
        unverified = broker.fleet_view()
    assert readiness(unverified)[peer.base]['detail'] == gap
    assert facades.reads[0] == int(gap != 'capability_unavailable')
    target, record = route(unverified)
    assert target is None
    assert record['filtered'] and gap in record['filtered'][0]['reason']

    # A verified unloaded unit with no load estimate can start normally on release.
    facades.reserved.clear()
    broker._capability_at[peer.base] -= 16
    target, record = route(broker.fleet_view())
    assert target == peer.base.removesuffix('/livestack')
    assert record['expect'] == 'cold'


def unloaded_language():
    # Same narrow empty descriptor as a language facade without a running engine.
    return dict(kind='llm', ready=False, detail='no unit resident', units=['model-0'], resident=[])


def test_cold_route_survives_an_unrelated_descriptor_stall(facades, monkeypatch):
    import time
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'examples' / 'harmony-llm'))
    from fleet_route import choose

    peer, slow = facades.peers[:2]
    facades.language.add(0)
    facades.cold.add(0)
    facades.descriptors[0] = unloaded_language()
    broker = HostBroker(peers=[peer, slow], dispatch=False)
    broker.roster.register(peer.base, host_id='host-0', kinds=['llm'])
    broker.capability_ttl_s = 1.5
    broker.snapshot()

    def cold(view):
        node = readiness(view)[peer.base]
        target, record = choose(view, {'class': 'llm'}, [], 'http://router')
        assert target == peer.base.removesuffix('/livestack'), record.get('filtered')
        assert record['expect'] == 'cold'
        assert node['ready'] is False and not node['units'][0]['resident']

    cold(broker.fleet_view())
    facades.reads.clear()
    facades.stalled.add(1)
    broker.probe_ms.pop(slow.base)
    broker._capability_at[slow.base] -= 2
    first = broker._capability_at[peer.base]
    with ThreadPoolExecutor(1) as worker:
        owner = worker.submit(broker.fleet_view)
        try:
            assert facades.pending.wait(1)
            cold(broker.fleet_view())
            # A reader just beyond the first TTL must have actual new evidence.
            facades.release.wait(max(0, first + 1.55 - time.time()))
            assert not owner.done()
            cold(broker.fleet_view())
            assert first + .99 <= broker._capability_at[peer.base] < first + 1.5
            assert facades.reads == {0: 1, 1: 1}
        finally:
            facades.release.set()
        cold(owner.result(timeout=3))


@pytest.mark.parametrize('result', ['warm', 'held', 'failed'])
def test_cold_renewal_still_expires_and_respects_the_next_observation(facades, monkeypatch, result):
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'examples' / 'harmony-llm'))
    from fleet_route import choose

    peer = facades.peers[0]
    facades.language.add(0)
    facades.cold.add(0)
    facades.descriptors[0] = unloaded_language()
    broker = HostBroker(peers=[peer], dispatch=False)
    broker.roster.register(peer.base, host_id='host-0', kinds=['llm'])
    broker.capability_ttl_s = 15
    broker.snapshot()

    def route(view):
        return choose(view, {'class': 'llm'}, [], 'http://router')

    assert route(broker.fleet_view())[1]['expect'] == 'cold'
    if result == 'warm':
        facades.cold.clear()
        facades.descriptors.clear()
        broker.snapshot()
    elif result == 'held':
        facades.reserved.add(0)
    else:
        facades.failed.add(0)
    facades.reads.clear()
    facades.stalled.add(0)
    broker._capability_at[peer.base] -= 11
    with ThreadPoolExecutor(1) as worker:
        refreshing = worker.submit(broker.fleet_view)
        try:
            assert facades.pending.wait(1)
            assert not readiness(broker.fleet_view())[peer.base]['ready']
            broker._capability_at[peer.base] -= 5
            target, record = route(broker.fleet_view())
            assert target is None and 'capability_pending' in record['filtered'][0]['reason']
        finally:
            facades.release.set()
        view = refreshing.result(timeout=3)
    target, record = route(view)
    if result == 'warm':
        assert target == peer.base.removesuffix('/livestack')
        assert record['expect'] == 'warm'
    else:
        reason = 'device_reserved' if result == 'held' else 'capability_failed'
        assert target is None and reason in record['filtered'][0]['reason']
        broker._capability_at[peer.base] -= 11
        assert route(broker.fleet_view())[0] is None
    assert facades.reads == {0: 1}


def test_only_explicit_measured_cold_language_workers_get_early_reads(facades):
    cases = [
        {}, {'detail': 'no unit resident; foreign listener'}, {'device_busy': 'leased'},
        {'resident': ['model-0']}, {'detail': 'readiness probe failed'}, {'units': []},
        {'kind': 'embed'}, {'ready': None}, {'units': [None]}, {'resident': None}, {},
    ]
    peers = facades.peers[:len(cases)]
    for i, overrides in enumerate(cases):
        facades.descriptors[i] = {**unloaded_language(), 'units': ['model-' + str(i)], **overrides}
        facades.cold.add(i)
    broker = HostBroker(peers=peers, dispatch=False)
    broker.capability_ttl_s = 15
    broker.snapshot()
    broker.fleet_view()
    broker.probe_ms.pop(peers[-1].base)
    facades.reads.clear()
    for peer in peers:
        broker._capability_at[peer.base] -= 11
    view = broker.fleet_view()
    assert facades.reads == {0: 1}
    assert all(node['ready'] is False or node['ready'] is None for node in readiness(view).values())


def test_concurrent_view_shows_available_proof_without_blocking_or_duplicate_probes(facades):
    slow, fast = facades.peers[:2]
    broker = HostBroker(peers=[slow, fast], dispatch=False)
    broker.snapshot()
    facades.reads.clear()
    facades.stalled.add(0)
    with ThreadPoolExecutor(2) as worker:
        first = worker.submit(broker.fleet_view)
        try:
            assert facades.pending.wait(2)
            assert facades.fast.wait(1), 'healthy descriptor is blocked on the first server'
            assert not first.done()
            # Wait for the successful response to reach the controller's cache.
            for _ in range(40):
                if fast.base in broker._capabilities:
                    break
                facades.release.wait(.01)
            second = readiness(worker.submit(broker.fleet_view).result(timeout=1))
            assert second[fast.base]['ready'] is True
            assert second[slow.base]['ready'] is False
            assert second[slow.base]['detail'] == 'capability_pending'
            assert facades.reads == {0: 1, 1: 1}
        finally:
            facades.release.set()
        final = readiness(first.result(timeout=4))
    assert final[slow.base]['ready'] is True
    assert final[fast.base]['ready'] is True
    assert all(r['ready'] for r in readiness(broker.fleet_view()).values())
    assert facades.reads == {0: 1, 1: 1}


def test_fleet_readiness_limit_and_failure_do_not_extend_expired_proof(facades):
    broker = HostBroker(peers=facades.peers, dispatch=False)
    broker.snapshot()
    facades.reads.clear()
    facades.high = 0
    facades.arrived.clear()
    facades.stalled.update(range(14))
    with ThreadPoolExecutor(2) as worker:
        first = worker.submit(broker.fleet_view)
        try:
            assert facades.arrived.wait(2)
            second = readiness(worker.submit(broker.fleet_view).result(timeout=1))
            assert len(second) == 14
            assert all(r['ready'] is False for r in second.values())
            assert sum(facades.reads.values()) == 6
        finally:
            facades.release.set()
        assert all(x['ready'] for x in readiness(first.result(timeout=6)).values())
    assert facades.high == 6
    assert facades.reads == {i: 1 for i in range(14)}
    peer = facades.peers[1]
    broker._capability_at[peer.base] -= broker.capability_ttl_s + 1
    facades.failed.add(1)
    broken = readiness(broker.fleet_view())[peer.base]
    assert not broken['ready'] and broken['detail'] == 'capability_failed'
    assert not readiness(broker.fleet_view())[peer.base]['ready']
    assert facades.reads[1] == 2
    assert len(facades.reads) == 14


def test_failed_capability_after_success_is_not_a_cached_success(facades):
    peer = facades.peers[0]
    broker = HostBroker(peers=[peer], dispatch=False)
    broker.snapshot()
    assert readiness(broker.fleet_view())[peer.base]['ready']
    broker._capability_at[peer.base] -= broker.capability_ttl_s + 1
    facades.failed.add(0)
    broken = readiness(broker.fleet_view())[peer.base]
    assert broken['ready'] is False
    assert broken['detail'] == 'capability_failed'
    assert not readiness(broker.fleet_view())[peer.base]['ready']
    assert facades.reads[0] == 3


def test_a_non_cached_success_is_visible_once_per_request(facades):
    peer = facades.peers[0]
    broker = HostBroker(peers=[peer], dispatch=False)
    broker.capability_ttl_s = 0
    for _ in range(2):
        assert readiness(broker.fleet_view())[peer.base]['ready'] is True
    assert facades.reads == {0: 2}


def test_prune_during_descriptor_read_drops_the_prior_observation(facades):
    peer = facades.peers[0]
    now = [0.]
    broker = HostBroker(peers=[peer], dispatch=False, clock=lambda: now[0],
                        membership=MembershipPolicy(suspect_after_s=60, mia_after_s=90,
                                                    prune_after_s=120, prune_seeds=True))
    broker.snapshot()
    assert readiness(broker.fleet_view())[peer.base]['ready']
    broker._capability_at[peer.base] -= broker.capability_ttl_s + 1
    facades.stalled.add(0)
    with ThreadPoolExecutor(1) as worker:
        first = worker.submit(broker.fleet_view)
        try:
            assert facades.pending.wait(2)
            now[0] = 121
            assert broker.prune_absent() == [peer.base]
            broker.register_url(peer.base, RestPeer)
        finally:
            facades.release.set()
        assert not readiness(first.result(timeout=3))[peer.base].get('ready')
    assert peer.base not in broker._capability_at
    assert peer.base not in broker._capabilities
    assert peer.base not in broker._capability_observed_at_ms
    assert peer.base not in broker.probe_ms
    assert readiness(broker.fleet_view())[peer.base]['ready'] is True


def test_live_descriptor_is_not_queued_behind_a_full_window_of_missing_peers(facades):
    peers, now = facades.peers[:7], [0.]
    broker = HostBroker(peers=peers, dispatch=False, clock=lambda: now[0],
                        membership=MembershipPolicy(suspect_after_s=60, mia_after_s=90))
    broker.snapshot()
    assert all(x['ready'] for x in readiness(broker.fleet_view()).values())
    now[0] += 100
    for peer in peers:
        broker._capability_at[peer.base] -= broker.capability_ttl_s + 1
    broker.roster.mark_seen(peers[-1].base)
    assert broker.roster.state_of(peers[0].base) == 'mia'
    facades.reads.clear()
    facades.arrived.clear()
    facades.stalled.update(range(6))
    with ThreadPoolExecutor(1) as worker:
        refresh = worker.submit(broker.fleet_view)
        try:
            assert facades.arrived.wait(2)
            # Six in flight can include our healthy server. Wait for the
            # controller to consume its reply before asking for a second view.
            for _ in range(50):
                if facades.reads[6] and sum(facades.reads.values()) == 7:
                    break
                facades.release.wait(.01)
            overlapping = readiness(broker.fleet_view())
            assert overlapping[peers[-1].base]['ready'] is True
            assert all(overlapping[p.base]['detail'] == 'capability_pending' for p in peers[:-1])
        finally:
            facades.release.set()
        assert all(x['ready'] for x in readiness(refresh.result(timeout=4)).values())
    assert facades.reads == {i: 1 for i in range(7)}


def test_four_embedding_nodes_renew_while_the_proof_is_still_valid(facades, monkeypatch):
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'examples' / 'harmony-llm'))
    from fleet_embed import embed_nodes, pick_all

    peers = facades.peers[:4]
    facades.embedding.update(range(4))
    broker = HostBroker(peers=peers, dispatch=False)
    broker.capability_ttl_s = 15
    broker.snapshot()

    def matches(view):
        return pick_all({'class': 'embed', 'model': 'test-vectors'}, embed_nodes([view]))

    assert len(matches(broker.fleet_view())) == 4
    facades.reads.clear()
    facades.stalled.update(range(4))
    for peer in peers:
        broker._capability_at[peer.base] -= 11
    before = dict(broker._capability_at)
    with ThreadPoolExecutor(2) as worker:
        refreshing = worker.submit(broker.fleet_view)
        try:
            assert facades.pending.wait(1), 'all four renewals are postponed until hard expiry'
            # No recursive wait, no fabricated timestamp, no duplicate I/O.
            overlap = worker.submit(broker.fleet_view).result(timeout=1)
            assert len(matches(overlap)) == 4
            assert broker._capability_at == before
            for peer in peers:
                broker._capability_at[peer.base] -= 5
            expired = worker.submit(broker.fleet_view).result(timeout=1)
            assert matches(expired) == []
            assert all(n['detail'] == 'capability_pending' for n in readiness(expired).values())
        finally:
            facades.release.set()
        assert len(matches(refreshing.result(timeout=3))) == 4
    assert len(matches(broker.fleet_view())) == 4
    assert facades.reads == {i: 1 for i in range(4)}


@pytest.mark.parametrize('failed', [False, True])
def test_live_renewal_during_a_full_window_of_silent_descriptors(facades, monkeypatch, failed):
    """Real facade replies must be visible while other HTTP calls are still blocked."""
    import time
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'examples' / 'harmony-llm'))
    from fleet_embed import embed_nodes, pick_all

    peers = facades.peers[:9]
    facades.embedding.update(range(3))
    broker = HostBroker(peers=peers, dispatch=False)
    broker.capability_ttl_s = 6
    broker.snapshot()
    need = {'class': 'embed', 'model': 'test-vectors'}
    assert len(pick_all(need, embed_nodes([broker.fleet_view()]))) == 3

    facades.reads.clear()
    facades.high = 0
    facades.stalled.update(range(3, 9))
    if failed:
        facades.failed.add(1)
    for p in peers[3:]:
        broker.probe_ms.pop(p.base)
        broker._capability_at[p.base] -= 7
    # The three verified peers will become due 350 ms into the blocked round.
    start = time.time()
    for p in peers[:3]:
        broker._capability_at[p.base] = start - 3.65
    with ThreadPoolExecutor(2) as worker:
        owner = worker.submit(broker.fleet_view)
        try:
            assert facades.pending.wait(1)
            before = worker.submit(broker.fleet_view).result(timeout=1)
            assert len(pick_all(need, embed_nodes([before]))) == 3
            limit = time.monotonic() + 1.6
            while any(broker._capability_at[p.base] < start for p in peers[:3]):
                assert time.monotonic() < limit, 'live descriptors were blocked by unrelated timeouts'
                facades.release.wait(.01)
            assert all(broker._capability_at[p.base] >= start + .34 for p in peers[:3])
            assert not owner.done()
            overlap = worker.submit(broker.fleet_view).result(timeout=1)
            assert len(pick_all(need, embed_nodes([overlap]))) == (2 if failed else 3)
            if failed:
                assert readiness(overlap)[peers[1].base]['detail'] == 'capability_failed'
            assert facades.high <= 6
        finally:
            facades.release.set()
        final = owner.result(timeout=4)
    assert len(pick_all(need, embed_nodes([final]))) == (2 if failed else 3)
    assert facades.reads == {i: 1 for i in range(9)}
    assert facades.live == 0


def test_later_readers_can_renew_again_without_repeating_slow_or_negative_reads(facades):
    import time

    peers = facades.peers[:4]
    broker = HostBroker(peers=peers, dispatch=False)
    broker.snapshot()
    facades.unready.add(2)
    broker.capability_ttl_s = 1.5
    broker.probe_ms.pop(peers[3].base)
    facades.stalled.add(3)
    facades.reads.clear()
    facades.fast.clear()
    with ThreadPoolExecutor(1) as worker:
        owner = worker.submit(broker.fleet_view)
        try:
            assert facades.fast.wait(1)
            assert facades.pending.wait(1)
            cutoff = time.monotonic() + 1.75
            while time.monotonic() < cutoff:
                view = readiness(broker.fleet_view())
                assert not view[peers[3].base]['ready']
                facades.release.wait(.06)
            assert not owner.done()
            assert all(view[p.base]['ready'] for p in peers[:2])
            assert not view[peers[2].base]['ready']
            assert facades.reads == {0: 2, 1: 2, 2: 1, 3: 1}
        finally:
            facades.release.set()
        owner.result(timeout=4)
    assert not [t for t in threading.enumerate() if t.name.startswith('fleet-read')]


@pytest.mark.parametrize('demand', [False, True])
def test_idle_owner_renews_only_after_new_interest_even_past_the_window_start(facades, demand):
    import time

    peers = facades.peers[:3]
    broker = HostBroker(peers=peers, dispatch=False)
    broker.snapshot()
    broker.capability_ttl_s = 2.1
    broker.probe_ms.pop(peers[2].base)
    facades.stalled.add(2)
    facades.reads.clear()
    with ThreadPoolExecutor(1) as worker:
        owner = worker.submit(broker.fleet_view)
        try:
            assert facades.pending.wait(1)
            limit = time.monotonic() + 1
            while any(p.base not in broker._capability_at for p in peers[:2]):
                assert time.monotonic() < limit
                facades.release.wait(.01)
            # No demand until 250 ms into the 700 ms renewal window.
            facades.release.wait(1.65)
            assert facades.reads == {0: 1, 1: 1, 2: 1}
            if demand:
                view = readiness(broker.fleet_view())
                assert all(view[p.base]['ready'] for p in peers[:2])
            facades.release.wait(.65)
            assert not owner.done()
            assert facades.reads == {0: 1 + demand, 1: 1 + demand, 2: 1}
        finally:
            facades.release.set()
        final = readiness(owner.result(timeout=3))
    assert all(final[p.base]['ready'] is demand for p in peers[:2])


@pytest.mark.parametrize('cached', [False, True])
def test_http_refresh_over_budget_keeps_one_owner_and_publishes_completion(facades, monkeypatch, cached):
    from concurrent.futures import TimeoutError
    from livestack_node import fleet_probes

    monkeypatch.setattr(fleet_probes, 'VIEW_WAIT_S', .32)
    peers = facades.peers[:9]
    broker = HostBroker(peers=peers, dispatch=False)
    broker.capability_ttl_s = 15 if cached else 0
    broker.snapshot()
    facades.reads.clear()
    facades.high = 0
    facades.fast.clear()
    facades.stalled.update(range(2, 9))
    with fleet_client(monkeypatch, broker) as client, ThreadPoolExecutor(2) as worker:
        first = worker.submit(client.get, '/fleet')
        try:
            assert facades.pending.wait(1)
            assert facades.fast.wait(1)
            if cached:
                returned = readiness(first.result(timeout=1.2).json())
                for _ in range(3):
                    current = readiness(worker.submit(client.get, '/fleet').result(timeout=1).json())
                    for view in (returned, current):
                        assert all(view[p.base]['ready'] for p in peers[:2])
                        assert all(view[p.base]['detail'] == 'capability_pending' for p in peers[2:])
                assert max(facades.reads.values()) == 1
            else:
                with pytest.raises(TimeoutError):
                    first.result(timeout=.7)
            assert facades.high <= 6
        finally:
            facades.release.set()
        if cached:
            pause = threading.Event()
            for _ in range(200):
                if all(p.base in broker._capability_at for p in peers):
                    break
                pause.wait(.01)
            assert all(p.base in broker._capability_at for p in peers)
            final = client.get('/fleet')
        else:
            final = first.result(timeout=2)
        assert all(v['ready'] for v in readiness(final.json()).values())
        assert facades.reads == {i: 1 for i in range(len(peers))}


def test_late_owner_fault_is_reported_once_and_does_not_wedge_refresh(facades, monkeypatch, caplog):
    # HTTP errors are descriptor values. Only a coordinator fault can
    # exercise propagation of an exception after the response was sent.
    from livestack_node import fleet_probes

    monkeypatch.setattr(fleet_probes, 'VIEW_WAIT_S', .25)
    peer = facades.peers[0]
    broker = HostBroker(peers=[peer], dispatch=False)
    broker.snapshot()
    facades.stalled.add(0)
    read = fleet_probes._descriptor

    def broken(item):
        assert read(item)['ready'] is True
        raise RuntimeError('test coordinator fault')

    with monkeypatch.context() as patch:
        patch.setattr(fleet_probes, '_descriptor', broken)
        try:
            assert readiness(broker.fleet_view())[peer.base]['detail'] == 'capability_pending'
            assert facades.pending.is_set()
            tail = broker._view_demand.scan
            assert tail and not tail.done()
        finally:
            facades.release.set()
        assert isinstance(tail.exception(timeout=2), RuntimeError)
    with pytest.raises(RuntimeError, match='test coordinator fault'):
        broker.fleet_view()
    assert readiness(broker.fleet_view())[peer.base]['ready']
    assert 'fleet capability scan failed: RuntimeError' in caplog.text
    assert 'test coordinator fault' not in caplog.text


def test_early_capability_failure_supersedes_positive_immediately(facades):
    peer = facades.peers[0]
    broker = HostBroker(peers=[peer], dispatch=False)
    broker.capability_ttl_s = 15
    broker.snapshot()
    assert readiness(broker.fleet_view())[peer.base]['ready']
    broker._capability_at[peer.base] -= 11
    facades.failed.add(0)
    facades.reads.clear()
    row = readiness(broker.fleet_view())[peer.base]
    assert row['ready'] is False and row['detail'] == 'capability_failed'
    assert peer.base not in broker._capability_observed_at_ms
    broker._capability_at[peer.base] -= 11
    facades.failed.clear()
    assert not readiness(broker.fleet_view())[peer.base]['ready']
    assert facades.reads == {0: 1}


@pytest.mark.parametrize('ttl,elapsed,dispatch,expected', [
    (15, 7, False, 0), (15, 11, False, 1), (9, 7, False, 1),
    (60, 51, False, 0), (60, 57, False, 1), (15, 11, True, 0),
])
def test_refresh_lead_is_bounded_and_only_for_live_ready_observers(
        facades, ttl, elapsed, dispatch, expected):
    active, unready, unmeasured = facades.peers[:3]
    facades.unready.add(1)
    broker = HostBroker(peers=[active, unready, unmeasured], dispatch=dispatch)
    broker.capability_ttl_s = ttl
    broker.snapshot()
    first = readiness(broker.fleet_view())
    assert first[active.base]['ready'] and not first[unready.base]['ready']
    broker.probe_ms.pop(unmeasured.base)
    facades.reads.clear()
    for peer in (active, unready, unmeasured):
        broker._capability_at[peer.base] -= elapsed
    second = readiness(broker.fleet_view())
    assert second[active.base]['ready'] and not second[unready.base]['ready']
    assert facades.reads[0] == expected
    assert facades.reads[1] == facades.reads[2] == 0


def fleet_client(monkeypatch, broker):
    from fastapi.testclient import TestClient
    from livestack_node.hostd import build_app

    monkeypatch.setenv('LIVESTACK_REPLAN_INTERVAL', '0')
    return TestClient(build_app(broker))


@pytest.mark.parametrize('prior', [False, True])
def test_first_http_view_has_measured_model_before_reconcile(facades, monkeypatch, prior):
    peer = facades.peers[0]
    facades.embedding.add(0)
    broker = HostBroker(peers=[peer], dispatch=False)
    if prior:
        broker.snapshot()
    with fleet_client(monkeypatch, broker) as client:
        for _ in range(3):
            answer = client.get('/fleet')
            assert answer.status_code == 200
            row = readiness(answer.json())[peer.base]
            assert row['state'] == 'fresh' and row['ready']
            assert row.get('units'), 'initial fleet view reported ready with no unit'
            assert row['units'][0]['attributes']['model'] == 'test-vectors'
    # One residence and one descriptor, whether HTTP or the periodic observer starts first.
    assert facades.reads == {0: 2}


@pytest.mark.parametrize('first_http', [False, True])
def test_cold_http_inventory_is_single_flight_and_nonblocking(facades, monkeypatch, first_http):
    peer = facades.peers[0]
    broker = HostBroker(peers=[peer], dispatch=False)
    facades.stalled.add(0)
    with fleet_client(monkeypatch, broker) as client, ThreadPoolExecutor(2) as pool:
        first = pool.submit(client.get, '/fleet') if first_http else pool.submit(broker.snapshot)
        try:
            assert facades.pending.wait(2)
            second = pool.submit(client.get, '/fleet').result(timeout=1)
            assert second.status_code == 503
            assert second.json()['detail'] == 'fleet_inventory_pending'
            assert not first.done()
            assert facades.reads == {0: 1}
        finally:
            facades.release.set()
        first.result(timeout=3)
        row = readiness(client.get('/fleet').json())[peer.base]
        assert row['ready'] and row['units']
    assert facades.reads == {0: 2}


def test_failed_first_peer_keeps_membership_without_a_probe_per_reader(facades, monkeypatch):
    facades.failed.add(0)
    peer = facades.peers[0]
    broker = HostBroker(peers=[peer], dispatch=False)
    with fleet_client(monkeypatch, broker) as client:
        for _ in range(3):
            res = client.get('/fleet')
            assert res.status_code == 200
            row = readiness(res.json())[peer.base]
            assert not row.get('units') and row['ready'] is False
    assert facades.reads == {0: 2}


def test_empty_view_does_not_consume_first_inventory(facades, monkeypatch):
    peer = facades.peers[0]
    broker = HostBroker(peers=[], dispatch=False)
    with fleet_client(monkeypatch, broker) as client:
        assert not readiness(client.get('/fleet').json())
        assert not facades.reads
        broker.register_url(peer.base, RestPeer)
        assert readiness(client.get('/fleet').json())[peer.base].get('units')
    assert facades.reads == {0: 2}


def test_host_read_does_not_initiate_inventory(facades, monkeypatch):
    peer = facades.peers[0]
    broker = HostBroker(peers=[peer], dispatch=True)
    with fleet_client(monkeypatch, broker) as client:
        assert readiness(client.get('/fleet').json())[peer.base]['ready']
    assert facades.reads == {0: 1}


def test_initial_view_waits_for_real_classes_together(facades, monkeypatch):
    monkeypatch.setenv('LIVESTACK_FLEET_STARTUP_CLASSES', 'llm, embed')
    model, vector = facades.peers[:2]
    facades.language.add(0)
    facades.embedding.add(1)
    broker = HostBroker(peers=[vector], dispatch=False)
    broker.capability_ttl_s = 0  # change the real descriptor between observations
    with fleet_client(monkeypatch, broker) as client:
        early = client.get('/fleet')
        assert early.status_code == 503
        assert early.json()['detail'] == {
            'reason': 'fleet_registration_pending', 'missing_classes': ['llm']}
        assert early.headers['retry-after'] == '1'
        assert 'hosts' not in early.json()
        broker.register_url(model.base, RestPeer)
        # An announcement and a ready descriptor do not supply a measured unit.
        assert client.get('/fleet').status_code == 503
        broker.snapshot()
        facades.unready.add(1)
        assert client.get('/fleet').json()['detail']['missing_classes'] == ['embed']
        facades.unready.clear()
        answer = client.get('/fleet')
        assert answer.status_code == 200
        assert all(row.get('units') and row['ready'] for row in readiness(answer.json()).values())
        facades.unready.add(0)
        after = client.get('/fleet')
        assert after.status_code == 200
        assert not readiness(after.json())[model.base]['ready']


def test_registration_window_does_not_reprobe_or_accept_kind_only(facades, monkeypatch):
    monkeypatch.setenv('LIVESTACK_FLEET_STARTUP_CLASSES', 'llm')
    peer = facades.peers[0]  # ready and kind=llm but no unit attributes
    broker = HostBroker(peers=[peer], dispatch=False)
    with fleet_client(monkeypatch, broker) as client:
        for _ in range(3):
            assert client.get('/fleet').status_code == 503
    assert facades.reads == {0: 2}


def test_registration_timeout_reports_actual_absence(facades, monkeypatch):
    from livestack_node import observer_startup
    at = [10.]
    monkeypatch.setattr(observer_startup, 'monotonic', lambda: at[0])
    monkeypatch.setenv('LIVESTACK_FLEET_STARTUP_CLASSES', 'llm,embed')
    peer = facades.peers[0]
    facades.embedding.add(0)
    broker = HostBroker(peers=[peer], dispatch=False)
    with fleet_client(monkeypatch, broker) as client:
        at[0] += 29.99
        assert client.get('/fleet').status_code == 503
        at[0] = 40.
        response = client.get('/fleet')
        assert response.status_code == 200
        view = response.json()
        assert 'fleet_registration_incomplete' in view['degraded']
        assert view['missing_startup_classes'] == ['llm']
        assert list(readiness(view)) == [peer.base]
    assert facades.reads == {0: 2}


def test_registration_requires_fresh_membership_and_protects_older_readers(facades, monkeypatch):
    monkeypatch.setenv('LIVESTACK_FLEET_STARTUP_CLASSES', 'llm')
    peer = facades.peers[0]
    facades.language.add(0)
    broker = HostBroker(peers=[peer], dispatch=False)
    broker.snapshot()
    broker.roster.mark_degraded(peer.base, probe_every_s=0)
    original = broker.fleet_view
    pending = threading.Event()
    release = threading.Event()

    def delayed_view():
        view = original()
        if not pending.is_set():
            # Delay just this read after taking a real snapshot. This temporal
            # interleaving is not controllable by delaying the HTTP peer.
            assert readiness(view)[peer.base]['state'] == 'suspect'
            pending.set()
            assert release.wait(5)
        return view

    monkeypatch.setattr(broker, 'fleet_view', delayed_view)
    with fleet_client(monkeypatch, broker) as client, ThreadPoolExecutor(1) as pool:
        first = pool.submit(client.get, '/fleet')
        try:
            assert pending.wait(4)
            broker.snapshot()
            assert client.get('/fleet').status_code == 200
        finally:
            release.set()
        assert first.result(timeout=4).status_code == 503


@pytest.mark.parametrize('setting', ['llm,', 'x' * 65, 'a,b,c,d,e,f,g,h,i', 'a / b'])
def test_registration_declaration_is_bounded_and_observer_only(facades, monkeypatch, setting):
    monkeypatch.setenv('LIVESTACK_FLEET_STARTUP_CLASSES', setting)
    with pytest.raises(ValueError, match='LIVESTACK_FLEET_STARTUP_CLASSES'):
        fleet_client(monkeypatch, HostBroker(peers=[], dispatch=False))
    with fleet_client(monkeypatch, HostBroker(peers=[], dispatch=True)) as client:
        assert client.get('/fleet').status_code == 200
