"""Workload clients reach a REAL authority through meshlinkd (openspec/changes/workloads-over-meshlink).

The authority and the edge relay are the real servers. `meshlinkd` is stood in for by a
small Unix-socket server that speaks its local API byte for byte (one JSON line;
`roster` -> roster JSON, `connect` -> `ok\\n` + spliced stream or `err ...\\n`;
meshlink rust/meshlinkd/src/run.rs `api`), because a real daemon needs an enrolled
identity. `test_live_meshlinkd_stream` runs the same dial against the host's real
meshlinkd when LIVESTACK_MESHLINK_LIVE_TARGET names a service (e.g. `harmony@<host>`)."""
import hashlib
import json
import os
import shutil
import socket
import socketserver
import sys
import tempfile
import threading
import urllib.error

import pytest

from livestack_node import meshlink_dial, transport
from livestack_node.workloads.client import WorkloadClient
from livestack_node.workloads.edge_forward import Budget, EdgeForwarder
from livestack_node.workloads.http import Principal, WorkloadServer
from livestack_node.workloads.store import WorkloadStore
from livestack_node.workloads.transfer import InputTransfer
from livestack_node.workloads.worker import WorkloadWorker

KEY = 'k'*32


def serve(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread


def splice(a, b):
    def pump(src, dst):
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except OSError:
            pass
        finally:
            for s in (src, dst):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
    threads = [threading.Thread(target=pump, args=p, daemon=True) for p in ((a, b), (b, a))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


class Meshlinkd(socketserver.ThreadingUnixStreamServer):
    """meshlinkd's local API: `services` maps (label, svc) -> loopback port; `refuse` is a
    set of svc names whose connect answers `err`. Records every op it served."""
    daemon_threads = True

    def __init__(self, path, services, roster_hosts):
        self.services, self.roster_hosts, self.refuse, self.ops = services, roster_hosts, set(), []

        class Handler(socketserver.BaseRequestHandler):
            def handle(handler):
                line = b''
                while not line.endswith(b'\n'):
                    chunk = handler.request.recv(1)
                    if not chunk:
                        return
                    line += chunk
                op = json.loads(line)
                self.ops.append(op)
                if op['op'] == 'roster':
                    hosts = [dict(label=label, direct=[], services=[dict(svc=s, access='account', protocol='tcp')
                                                                   for s in svcs])
                             for label, svcs in self.roster_hosts.items()]
                    handler.request.sendall(json.dumps(dict(account='zz:test', hosts=hosts)).encode()+b'\n')
                    return
                port = self.services.get((op.get('target'), op.get('svc')))
                if op['op'] != 'connect' or port is None or op['svc'] in self.refuse:
                    handler.request.sendall(b'err no path to %s/%s\n' % (op.get('target', '').encode(),
                                                                       op.get('svc', '').encode()))
                    return
                upstream = socket.create_connection(('127.0.0.1', port))
                handler.request.sendall(b'ok\n')
                splice(handler.request, upstream)
        super().__init__(path, Handler)

    def connects(self, svc):
        return sum(1 for op in self.ops if op['op'] == 'connect' and op['svc'] == svc)


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    store = WorkloadStore(tmp_path/'authority/jobs.db', handlers={'test.v1'})
    authority = WorkloadServer(('127.0.0.1', 0), store, [
        Principal('owner', 'a'*32, 'caller', ('test.v1',)),
        Principal('worker', 'w'*32, 'worker', worker='cn-1', host='cn'),
    ])
    serve(authority)
    port = authority.server_port
    sockdir = tempfile.mkdtemp(prefix='ml')  # AF_UNIX paths are short; tmp_path may not fit
    daemon = Meshlinkd(os.path.join(sockdir, 'meshlinkd.sock'),
                       {('node-a', 'harmony-workloads'): port, ('node-a', 'harmony-objects'): port},
                       {'node-a': ['harmony-workloads', 'harmony-objects', 'ssh'], 'node-b': ['ssh']})
    serve(daemon)
    monkeypatch.setenv(meshlink_dial.SOCKET_ENV, daemon.server_address)
    monkeypatch.setattr(meshlink_dial, 'RESOLVER', meshlink_dial.Resolver())
    relays = []

    def relay():
        state = tmp_path/'relay'
        state.mkdir(exist_ok=True)
        server = EdgeForwarder(('127.0.0.1', 0), f'http://127.0.0.1:{port}', Budget(state/'budget.sqlite', 10**9),
                               'r'*32, KEY)
        relays.append(server)
        serve(server)
        return f'http://127.0.0.1:{server.server_port}'

    yield type('Fleet', (), dict(daemon=daemon, root=tmp_path, relay=staticmethod(relay)))
    for server in [daemon, authority, *relays]:
        server.shutdown()
        server.server_close()
    shutil.rmtree(sockdir, ignore_errors=True)


def blob(root, size, name):
    path = root/name
    path.write_bytes(os.urandom(size))
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


def test_submitter_and_worker_move_a_job_over_meshlink(fleet):
    # Before this change WorkloadClient refused any non-http(s) authority URL.
    caller = WorkloadClient('meshlink://harmony-workloads@node-a', 'a'*32)
    # 9 MiB: more than one resumable chunk, so the chunked upload path runs over the stream.
    source, digest = blob(fleet.root, 9*1024*1024, 'in.bin')
    uploaded = InputTransfer(WorkloadClient('meshlink://harmony-objects@node-a', 'a'*32)).put(source)
    assert uploaded == {'digest': digest, 'size': source.stat().st_size}
    caller.submit(dict(version=1, key='one', handler='test.v1', input_digest=digest, need={'cpu': 1}))

    # The worker names only the service; the roster says which host exposes it.
    worker = WorkloadClient('meshlink://harmony-workloads', 'w'*32)
    worker.request('worker/report', dict(boot='b1', report=dict(
        capacity={'cpu': 2}, available={'cpu': 2}, labels={}, handlers=['test.v1'], ready=True)))
    assignment = worker.request('worker/claim', {'boot': 'b1'})['assignment']
    transfer = InputTransfer(WorkloadClient('meshlink://harmony-objects', 'w'*32, timeout=60), authority_parallel=4)
    fetched = transfer.get(digest, fleet.root/'out/in.bin', assignment=assignment)
    assert hashlib.sha256(fetched.read_bytes()).hexdigest() == digest
    assert [e['route'] for e in transfer.last_trail if e['outcome'] == 'ok'] == ['meshlink']

    artifact, artifact_digest = blob(fleet.root, 5*1024*1024, 'artifact.bin')
    assert transfer.put(artifact, assignment=assignment)['digest'] == artifact_digest
    assert transfer.health()['single_route'] is False

    assert fleet.daemon.connects('harmony-workloads') >= 1
    assert fleet.daemon.connects('harmony-objects') >= 3
    # Control requests reuse one kept stream; the roster was read once for both services.
    assert sum(1 for op in fleet.daemon.ops if op['op'] == 'roster') == 2


def test_worker_runs_a_job_with_control_and_objects_on_separate_meshlink_services(fleet, tmp_path):
    script = tmp_path/'handler.py'
    script.write_text("import os, pathlib\n"
                      "pathlib.Path(os.environ['HARMONY_OUTPUT'], 'artifact').write_text(pathlib.Path('input').read_text())\n")
    config = dict(authority='meshlink://harmony-workloads', object_authority='meshlink://harmony-objects',
        token='w'*32, worker='cn-1', state_dir=str(tmp_path/'state'), workspace=str(tmp_path/'workspace'),
        require_dedicated_filesystem=False, lease_interval=.2, handler_runtimes={'python3': sys.executable},
        capacity={'cpu': 1, 'memory_bytes': 128*1024**2, 'disk_bytes': 64*1024**2},
        memory_reserve_bytes=0, disk_reserve_bytes=0, environment={'PATH': '/usr/bin:/bin'},
        handlers={'test.v1': dict(argv=[sys.executable, str(script)], outputs=['artifact'])})
    from livestack_node.workloads.archive import capture
    source = tmp_path/'source'
    source.mkdir()
    (source/'input').write_text('carried over meshlink')
    capture(source, ['input'], tmp_path/'source.tar')
    caller = WorkloadClient('meshlink://harmony-workloads@node-a', 'a'*32)
    digest = InputTransfer(caller).put(tmp_path/'source.tar')['digest']
    job = caller.submit(dict(version=1, key='w', handler='test.v1', input_digest=digest,
                             need={'cpu': .1, 'memory_bytes': 64*1024**2, 'disk_bytes': 16*1024**2}))
    before = fleet.daemon.connects('harmony-objects')
    worker = WorkloadWorker(config)
    try:
        assert [(r.name, r.descriptor.kind) for r in worker.transfer.routes.routes] == [('meshlink', 'meshlink')]
        assert worker.step()
    finally:
        worker.close()
    result = caller.get(job['id'])
    assert result['state'] == 'succeeded', result
    artifact = next(r for r in result['result']['result']['artifacts'] if r['name'] == 'artifact')
    returned = InputTransfer(caller).get(artifact['digest'], tmp_path/'returned')
    assert returned.read_text() == 'carried over meshlink'
    # Input download and artifact upload both rode the objects service.
    assert fleet.daemon.connects('harmony-objects') >= before+2


def test_refused_stream_falls_through_to_the_edge_relay(fleet):
    fleet.daemon.refuse.add('harmony-objects')
    url = fleet.relay()
    source, digest = blob(fleet.root, 1024*1024, 'in.bin')
    transfer = InputTransfer(WorkloadClient('meshlink://harmony-objects@node-a', 'a'*32),
                             doors=[dict(name='ashburn', client=WorkloadClient(url, 'a'*32), key=KEY, parallel=2)])
    assert transfer.put(source)['digest'] == digest
    outcomes = [(e['route'], e['outcome']) for e in transfer.last_trail if e['outcome'] in ('ok', 'failed')]
    assert outcomes == [('meshlink', 'failed'), ('ashburn', 'ok')]
    failed = next(e for e in transfer.last_trail if e['outcome'] == 'failed')
    assert 'meshlink_refused' in failed['reason']
    ok = next(e for e in transfer.last_trail if e['outcome'] == 'ok')
    assert ok['degraded_path'] == 'edge_relay_fallthrough'


def test_http_authority_keeps_the_doors_first(fleet):
    url = fleet.relay()
    transfer = InputTransfer(WorkloadClient('http://127.0.0.1:9', 'a'*32),
                             doors=[dict(name='ashburn', client=WorkloadClient(url, 'a'*32), key=KEY, parallel=2)])
    assert [(r.name, r.descriptor.kind, r.descriptor.priority) for r in transfer.routes.routes] == [
        ('ashburn', 'edge_relay', 0), ('authority', 'http', 1)]


def test_missing_daemon_is_named(fleet, monkeypatch):
    monkeypatch.setenv(meshlink_dial.SOCKET_ENV, str(fleet.root/'absent.sock'))
    with pytest.raises(urllib.error.URLError) as raised:
        WorkloadClient('meshlink://harmony-workloads@node-a', 'a'*32).request('capabilities')
    assert 'meshlink_unavailable' in str(raised.value) and 'absent.sock' in str(raised.value)


def test_ambiguous_and_missing_services_are_named_and_send_nothing(fleet):
    fleet.daemon.roster_hosts['node-b'].append('harmony-workloads')
    with pytest.raises(urllib.error.URLError) as raised:
        transport.dial('meshlink://harmony-workloads', 'GET', '/v1/workloads/capabilities')
    assert 'meshlink_ambiguous' in str(raised.value) and 'node-a, node-b' in str(raised.value)
    with pytest.raises(urllib.error.URLError) as raised:
        transport.dial('meshlink://nothing-here', 'GET', '/')
    assert 'meshlink_no_service' in str(raised.value)
    assert not any(op['op'] == 'connect' for op in fleet.daemon.ops)


def test_unpinned_resolution_is_dropped_when_the_host_refuses(fleet):
    resolver = meshlink_dial.RESOLVER
    assert resolver.label('harmony-objects', 5) == 'node-a'
    fleet.daemon.refuse.add('harmony-objects')
    with pytest.raises(meshlink_dial.MeshlinkDialError):
        meshlink_dial.open_stream('harmony-objects', None, 5)
    reads = sum(1 for op in fleet.daemon.ops if op['op'] == 'roster')
    resolver.label('harmony-objects', 5)
    assert sum(1 for op in fleet.daemon.ops if op['op'] == 'roster') == reads+1


def test_bad_meshlink_urls_are_refused_at_construction():
    for url in ('meshlink://Harmony@node-a', 'meshlink://harmony@node-a:80', 'meshlink://@node-a'):
        with pytest.raises(ValueError):
            WorkloadClient(url, 'a'*32)


@pytest.mark.skipif(not os.environ.get('LIVESTACK_MESHLINK_LIVE_TARGET'),
                    reason='set LIVESTACK_MESHLINK_LIVE_TARGET=<svc>@<label> (an HTTP service) to dial the real meshlinkd')
def test_live_meshlinkd_stream():
    target = os.environ['LIVESTACK_MESHLINK_LIVE_TARGET']
    try:
        status, _headers, _body = transport.dial('meshlink://'+target, 'GET', '/', timeout=30)
    except urllib.error.HTTPError as error:
        status = error.code  # any HTTP status proves HTTP ran over the real stream
    assert 100 <= status < 600
