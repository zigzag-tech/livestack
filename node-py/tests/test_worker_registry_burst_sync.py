"""Unrelated handler activations bump global registry generation without forcing a worker re-report.

Incident shape: benchday-e2e-handler-release-admin stages and activates several e2e/
compilation handlers sequentially (one global generation bump each). Mac Apple release
workers carry none of those handlers, so their handler_sync has releases=0 and identical
applicable defaults; re-reporting per bump made the 3-pass register loop exhaust itself
and raise handler_registry_changed_during_worker_sync (503).
"""
import hashlib
import io
import json
import sys
import tarfile
from pathlib import Path
from threading import Thread

import pytest

from livestack_node.workloads.client import WorkloadClient
from livestack_node.workloads.handler_installer import HandlerPackageStore
from livestack_node.workloads.handler_release import validate_manifest
from livestack_node.workloads.http import Principal, WorkloadServer
from livestack_node.workloads.store import WorkloadStore
from livestack_node.workloads.supervision import WorkerJournal
from livestack_node.workloads.transfer import InputTransfer
from livestack_node.workloads.worker import WorkloadWorker

FIXTURE = Path(__file__).parent/'fixtures'/'harmony-handler-release-v1'
MAC_BASE = {'backend': 'native', 'outputs': ['e2e-result.json'], 'max_seconds': 60}
UNRELATED = [f'e2e.u{i}.v1' for i in range(8)]


def make_package(tmp_path, handler_id, version):
    manifest = json.loads((FIXTURE/'manifest.json').read_text())
    manifest['handler_id'] = handler_id
    manifest['release_version'] = version
    manifest['platform'] = 'darwin'
    manifest['architecture'] = 'arm64'
    manifest['runtime_id'] = 'python3'
    checked = validate_manifest(manifest)
    entry = manifest['files'][0]
    archive_path = tmp_path/f'{handler_id}-{version}.tar'
    with tarfile.open(archive_path, 'w', format=tarfile.USTAR_FORMAT) as archive:
        content = (FIXTURE/entry['path']).read_bytes()
        info = tarfile.TarInfo(entry['path'])
        info.mode, info.size, info.mtime, info.uid, info.gid = entry['mode'], len(content), 0, 0, 0
        info.uname = info.gname = ''
        archive.addfile(info, io.BytesIO(content))
    archive_digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    return manifest, checked['release_digest'], archive_path, archive_digest


def stage_and_activate(admin, bundle, generation, tag):
    manifest, digest, archive, archive_digest = bundle
    uploaded = InputTransfer(admin).put(archive)
    assert uploaded['digest'] == archive_digest
    admin.request('handler-releases/stage', dict(manifest=manifest, release_digest=digest,
        archive_digest=archive_digest, archive_bytes=archive.stat().st_size))
    receipt = admin.request('handler-releases/activate', dict(handler_id=manifest['handler_id'],
        release_digest=digest, expected_generation=generation,
        request_id=hashlib.sha256(f'{tag}'.encode()).hexdigest()[:32]))
    return receipt['generation']


@pytest.fixture
def rig(tmp_path):
    handlers = {'mac.v1', *UNRELATED}
    store = WorkloadStore(tmp_path/'authority'/'jobs.db', handlers=handlers)
    principals = [
        Principal('operator', 'o'*32, 'admin', tuple(handlers)),
        Principal('worker', 'w'*32, 'worker', worker='mac-w1', host='mac-host')]
    policy = {'revision': 'burst-sync-test', 'retention_seconds': 86400,
              'handlers': {h: {'runtime_ids': ['python3'], 'backends': ['native']} for h in handlers}}
    server = WorkloadServer(('127.0.0.1', 0), store, principals, handler_release_policy=policy)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    state = tmp_path/'worker'
    state.mkdir()
    base_handlers = {'mac.v1': dict(MAC_BASE)}
    worker = WorkloadWorker.__new__(WorkloadWorker)
    worker.config = {'authority': f'http://127.0.0.1:{server.server_port}', 'token': 'w'*32}
    worker.client = WorkloadClient(worker.config['authority'], worker.config['token'], timeout=10)
    worker.transfer = InputTransfer(worker.client)
    worker.boot = 'boot-burst'
    worker.base_handlers = base_handlers
    worker.handlers = dict(base_handlers)
    worker.handler_packages = HandlerPackageStore(state/'packages', {'python3': sys.executable},
        base_handlers, platform_name='darwin', architecture='arm64')
    worker.handler_registry_state = worker.handler_packages.read_pointer()
    worker.handler_inventory = worker.handler_packages.inventory(
        worker.handler_registry_state['generation'], worker.handler_registry_state['defaults'])
    worker.handler_registry_failures = []
    worker.handler_platform_skips = []
    worker.handler_gc_receipts = []
    worker.journal = WorkerJournal(str(state))
    worker.task_environments = None
    capacity = {'cpu': 2, 'memory_bytes': 1024**3, 'disk_bytes': 1024**3}
    worker.report = lambda: dict(capacity=capacity, available=capacity, labels={},
                                handlers=['mac.v1'], ready=True, handler_inventory=worker.handler_inventory)

    real_request = worker.client.request
    calls = []
    def counted(route, body=None):
        if route == 'worker/report':
            calls.append(route)
        return real_request(route, body)
    worker.client.request = counted

    admin = WorkloadClient(worker.config['authority'], 'o'*32, timeout=10)
    try:
        yield dict(server=server, store=store, worker=worker, admin=admin, report_calls=calls, tmp=tmp_path)
    finally:
        worker.client.close()
        admin.close()
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def test_unrelated_generation_bumps_adopt_locally_without_rereport(rig):
    worker, admin = rig['worker'], rig['admin']
    gen = stage_and_activate(admin, make_package(rig['tmp'], UNRELATED[0], '1'), 0, 'a')
    assert worker.register()['ready'] is True
    first_reports = len(rig['report_calls'])
    assert first_reports == 1
    assert worker.handler_packages.read_pointer(verify=False)['generation'] == gen

    # Every subsequent worker/report coincides with two more unrelated activations,
    # like a continuous e2e handler release burst. This worker's own defaults never change.
    orig_client_request = worker.client.request
    tick = [0]
    def churning_request(route, body=None):
        result = orig_client_request(route, body)
        tick[0] += 1
        next_gen = server_gen(rig['server'])
        stage_and_activate(admin, make_package(rig['tmp'], UNRELATED[tick[0] % len(UNRELATED)], f'v{tick[0]}'),
                           next_gen, f'c{tick[0]}')
        return result
    worker.client.request = churning_request
    try:
        response = worker.register()
    finally:
        worker.client.request = orig_client_request
    assert isinstance(response, dict) and 'ready' in response
    # Exactly one worker/report: the unrelated bump after it must not force a second report.
    assert tick[0] == 1
    pointer = worker.handler_packages.read_pointer(verify=False)
    assert pointer == {'generation': worker.handler_registry_state['generation'], 'defaults': {}}
    assert gen <= pointer['generation'] < server_gen(rig['server'])
    assert worker.handler_inventory['generation'] == pointer['generation']
    assert worker.handler_inventory['defaults'] == {}


def server_gen(server):
    with server.store.transaction() as db:
        return db.execute('SELECT generation FROM handler_registry_state WHERE singleton=1').fetchone()['generation']


def test_relevant_release_still_downloads_activates_and_reports_inventory(rig):
    worker, admin = rig['worker'], rig['admin']
    mac_pkg = make_package(rig['tmp'], 'mac.v1', 'mac-a')
    gen = stage_and_activate(admin, mac_pkg, 0, 'm')
    response = worker.register()
    assert response['ready'] is True
    assert worker.handler_packages.read_pointer(verify=False) == {'generation': gen, 'defaults': {'mac.v1': mac_pkg[1]}}
    assert worker.handlers['mac.v1']['release_digest'] == mac_pkg[1]
    with rig['store'].transaction() as db:
        row = db.execute('SELECT report FROM workers WHERE id=?', ('mac-w1',)).fetchone()
    reported = json.loads(row['report'])['handler_inventory']
    assert reported['generation'] == gen and reported['defaults'] == {'mac.v1': mac_pkg[1]}


def test_never_converging_relevant_sync_returns_accepted_report_instead_of_503(rig, monkeypatch):
    worker = rig['worker']
    # Unit-level stub for _sync_handler_registry only: forces non-convergence every pass,
    # which real network timing cannot produce deterministically. The HTTP server and
    # client are real; all three worker/reports reach the authority's store.
    monkeypatch.setattr(worker, '_sync_handler_registry', lambda sync: True)
    response = worker.register()
    assert isinstance(response, dict) and 'ready' in response
    assert len(rig['report_calls']) == 3
    with rig['store'].transaction() as db:
        row = db.execute('SELECT seen FROM workers WHERE id=?', ('mac-w1',)).fetchone()
    assert row is not None and row['seen'] > 0
