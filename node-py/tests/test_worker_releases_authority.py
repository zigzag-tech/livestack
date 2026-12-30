"""Real HTTP authority tests for signed worker releases: publish, pull, download, bounded store, worker-status."""
import hashlib
import http.client
from io import BytesIO
import json
import os
from pathlib import Path
import stat
from threading import Thread
from urllib.parse import urlencode, urlparse
import urllib.error
import urllib.request

import pytest

from livestack_node.workloads import ed25519_pure, worker_releases as wr
from livestack_node.workloads.config import AuthorityConfig
from livestack_node.workloads.host_release import content_hash as tree_content_hash
from livestack_node.workloads.http import Principal, WorkloadServer
from livestack_node.workloads.roster import build as build_roster
from livestack_node.workloads.store import WorkloadStore
from livestack_node.workloads.worker import release_labels


def make_small_release(root, commit, tag='v'):
    """Small valid release dir (worker.py + input_cache.py) with matching RELEASE.json."""
    rel = Path(root) / ('livestack-' + commit[:8])
    pkg = rel / 'node-py' / 'livestack_node'
    (pkg / 'workloads').mkdir(parents=True, exist_ok=True)
    (pkg / '__init__.py').write_text('PKG = %r\n' % tag, encoding='utf-8')
    (pkg / 'workloads' / '__init__.py').write_text('', encoding='utf-8')
    (pkg / 'workloads' / 'worker.py').write_text('MARK = %r\n' % tag, encoding='utf-8')
    (pkg / 'workloads' / 'input_cache.py').write_text('CACHE = %r\n' % tag, encoding='utf-8')
    (rel / 'node-py' / 'LICENSE').write_text('license\n', encoding='utf-8')
    ch = tree_content_hash(str(rel))
    (rel / 'node-py' / 'RELEASE.json').write_text(json.dumps(dict(commit=commit, content_hash=ch, files=5)) + '\n',
                                                encoding='utf-8')
    return rel


def tarball_bytes(release_dir):
    buf = BytesIO()
    wr.build_bundle_tarball(release_dir, buf)
    return buf.getvalue()


@pytest.fixture
def api(tmp_path):
    store = WorkloadStore(tmp_path / 'state' / 'jobs.db', handlers={'a.v1'})
    server = WorkloadServer(('127.0.0.1', 0), store, [
        Principal('admin', 'a' * 32, 'admin', ('a.v1',)),
        Principal('caller', 'c' * 32, 'caller', ('a.v1',)),
        Principal('rollout', 'r' * 32, 'rollout'),
        Principal('w1', 'w' * 32, 'worker', worker='w1', host='h1'),
        Principal('w2', 'x' * 32, 'worker', worker='w2', host='h2'),
        Principal('reader', 'j' * 32, 'job_reader'),
    ])
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'

    def call(method, path, token='w' * 32, body=None, raw=False):
        data = body if isinstance(body, (bytes, bytearray)) else (
            json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(base + path, data=data, method=method,
                                     headers={'Authorization': 'Bearer ' + token,
                                              'Content-Type': 'application/gzip' if raw else 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                payload = resp.read()
                return resp.status, dict(resp.headers), payload if raw else json.loads(payload)
        except urllib.error.HTTPError as e:
            payload = e.read()
            try:
                return e.code, dict(e.headers), json.loads(payload)
            except ValueError:
                return e.code, dict(e.headers), payload

    yield dict(server=server, store=store, call=call, base=base, state_dir=tmp_path / 'state')
    server.shutdown()
    thread.join(timeout=5)
    server.server_close()


def http_publish(call, release_dir, token='a' * 32, commit=None):
    meta = json.loads((release_dir / 'node-py' / 'RELEASE.json').read_text())
    body = tarball_bytes(release_dir)
    query = urlencode(dict(release=release_dir.name, commit=commit or meta['commit']))
    status, _headers, answer = call('POST', '/v1/workloads/worker-releases/publish?' + query, token=token, body=body, raw=False)
    return status, _headers, answer


def test_pubkey_key_permissions_and_unpublished_404_and_job_reader_isolation(api):
    code, _h, pub = api['call']('GET', '/v1/workloads/worker-releases/pubkey', token='w' * 32)
    assert code == 200 and pub['alg'] == 'ed25519' and len(pub['public_key']) == 64
    key_path = api['state_dir'] / 'authority-release-ed25519.pem'
    assert key_path.is_file()
    if os.name != 'nt':
        assert stat.S_IMODE(key_path.stat().st_mode) == 0o600

    code, _h, err = api['call']('GET', '/v1/workloads/worker-releases/current')
    assert code == 404 and err['error'] == 'worker_release_not_published'
    code, _h, _e = api['call']('GET', '/v1/workloads/worker-releases/current', token='j' * 32)
    assert code == 403


def test_admin_publish_worker_pull_bundle_stream_signature_and_bounded_pruning(api):
    rel1 = make_small_release(api['state_dir'] / 'src', '1' * 40, 'one')
    t1a, t1b = tarball_bytes(rel1), tarball_bytes(rel1)
    assert t1a == t1b, 'deterministic tarball bytes must be byte-identical across builds'

    code, _h, env1 = http_publish(api['call'], rel1)
    assert code == 200, env1
    manifest = env1['envelope']['manifest']
    assert manifest['release'] == 'livestack-' + ('1' * 8) and manifest['commit'] == '1' * 40
    assert manifest['bundle_size'] == len(t1a) and manifest['bundle_sha256'] == hashlib.sha256(t1a).hexdigest()

    _, _, pub = api['call']('GET', '/v1/workloads/worker-releases/pubkey')
    assert ed25519_pure.verify(bytes.fromhex(pub['public_key']), wr.canonical_manifest_bytes(manifest),
                               bytes.fromhex(env1['envelope']['signature']))

    code, _h, got = api['call']('GET', '/v1/workloads/worker-releases/current', token='w' * 32)
    assert code == 200 and got['manifest']['bundle_sha256'] == manifest['bundle_sha256']
    code, headers, blob = api['call']('GET', '/v1/workloads/' + manifest['bundle_url'], token='w' * 32, raw=True)
    assert code == 200 and blob == t1a and int(headers['Content-Length']) == len(t1a)
    assert hashlib.sha256(blob).hexdigest() == manifest['bundle_sha256']

    # Local state-dir publish is visible to the running server with no restart (reads current.json per GET).
    local_store = wr.ReleaseStore(api['state_dir'])
    local_result = local_store.publish_release_dir(rel1)  # same content -> same bundle, fresh manifest
    assert local_result['envelope']['manifest']['bundle_sha256'] == manifest['bundle_sha256']

    # Publish 4 more bundles: store retains at most MAX_STORED_BUNDLES (3), active included.
    active_sha = None
    shas = []
    for i in range(2, 7):
        rel = make_small_release(api['state_dir'] / 'src', str(i) * 40, f'tag{i}')
        code, _h, env = http_publish(api['call'], rel)
        assert code == 200
        active_sha = env['envelope']['manifest']['bundle_sha256']
        shas.append(active_sha)
    stored = sorted(p.name for p in (api['state_dir'] / 'worker-releases' / 'bundles').glob('*.tar.gz'))
    assert len(stored) == 3 and (active_sha + '.tar.gz') in stored
    pruned_shas = [s for s in shas[:-1] if (s + '.tar.gz') not in stored]
    assert len(pruned_shas) == 2
    for old_sha in pruned_shas:
        code, _h, _ = api['call']('GET', '/v1/workloads/worker-releases/bundles/' + old_sha, token='w' * 32)
        assert code == 404
    code, _h, blob = api['call']('GET', '/v1/workloads/worker-releases/bundles/' + active_sha, token='w' * 32, raw=True)
    assert code == 200

    # Active bundle is never pruned even when its mtime is the oldest of all stored bundles.
    store_dir = api['state_dir'] / 'worker-releases' / 'bundles'
    active_file = store_dir / (active_sha + '.tar.gz')
    current_active = local_store.status()['manifest']['bundle_sha256']
    assert current_active == active_sha
    old_time = 1000000
    os.utime(str(active_file), (old_time, old_time))
    local_store.prune()
    assert active_file.exists(), 'active bundle pruned by mtime!'
    assert len(list(store_dir.glob('*.tar.gz'))) == 3

    rel_new = make_small_release(api['state_dir'] / 'src', '9' * 40, 'newest')
    code, _h, env_new = http_publish(api['call'], rel_new)
    assert code == 200
    new_active = env_new['envelope']['manifest']['bundle_sha256']
    assert not active_file.exists(), 'demoted old bundle with oldest mtime should now be pruned'
    assert (store_dir / (new_active + '.tar.gz')).exists()
    assert len(list(store_dir.glob('*.tar.gz'))) == 3


def test_non_admin_cannot_publish_and_invalid_uploads_are_refused_atomically(api):
    rel = make_small_release(api['state_dir'] / 'src', '3' * 40)
    code, _h, _ = http_publish(api['call'], rel, token='w' * 32)
    assert code == 403
    code, _h, _ = http_publish(api['call'], rel, token='r' * 32)
    assert code == 403
    assert api['call']('GET', '/v1/workloads/worker-releases/current')[0] == 404

    # Wrong commit query parameter: tarball RELEASE.json disagrees -> 400 and nothing published.
    code, _h, _ = http_publish(api['call'], rel, commit='4' * 40)
    assert code == 400
    assert api['call']('GET', '/v1/workloads/worker-releases/current')[0] == 404

    # Tarball with a path traversal member is rejected at publish time before touching current.json.
    evil_tar = BytesIO()
    import tarfile
    with tarfile.open(fileobj=evil_tar, mode='w:gz') as tar:
        data = b'pwned'
        info = tarfile.TarInfo('node-py/../../evil.txt')
        info.size = len(data)
        tar.addfile(info, BytesIO(data))
    query = urlencode(dict(release=rel.name, commit='3' * 40))
    code, _h, _ = api['call']('POST', '/v1/workloads/worker-releases/publish?' + query, token='a' * 32, body=evil_tar.getvalue(), raw=True)
    assert code == 400
    assert not (api['state_dir'].parent / 'evil.txt').exists()
    assert api['call']('GET', '/v1/workloads/worker-releases/current')[0] == 404

    # Rollout and caller roles CAN read published manifest and bundles (read-only).
    code, _h, _ = http_publish(api['call'], rel)
    assert code == 200
    for tok in ('r' * 32, 'c' * 32):
        assert api['call']('GET', '/v1/workloads/worker-releases/current', token=tok)[0] == 200


def _register_worker(store, wid, labels):
    report = dict(capacity={'cpu': 4, 'memory_bytes': 100}, available={'cpu': 4, 'memory_bytes': 100},
                  labels=labels, handlers=['a.v1'], ready=True)
    return store.register(wid, 'h1', 'boot-' + wid, report)


def test_worker_status_self_only_and_roster_labels_and_config_bounds(api):
    _register_worker(api['store'], 'w1', {'release': 'livestack-' + '1' * 8, 'release_commit': '1' * 12})
    _register_worker(api['store'], 'w2', {})

    code, _h, st = api['call']('GET', '/v1/workloads/worker-releases/worker-status', token='w' * 32)
    assert code == 200 and st['worker'] == 'w1' and st['ready'] and st['running'] == 0
    assert st['labels']['release'] == 'livestack-' + '1' * 8 and st['connected']
    code, _h, _ = api['call']('GET', '/v1/workloads/worker-releases/worker-status?worker=w2', token='w' * 32)
    assert code == 403
    code, _h, st2 = api['call']('GET', '/v1/workloads/worker-releases/worker-status?worker=w2', token='a' * 32)
    assert code == 200 and st2['worker'] == 'w2'

    for bad in (0, 11):
        with pytest.raises(ValueError):
            wr.ReleaseStore(api['state_dir'] / 'other', max_bundles=bad)

    cfg_base = dict(state_dir='/tmp/x', handlers=['a.v1'], principals=[])
    AuthorityConfig(**dict(cfg_base, worker_releases_max_bundles=3))
    with pytest.raises(ValueError):
        AuthorityConfig(**dict(cfg_base, worker_releases_max_bundles=99))


def test_worker_release_labels_helper(tmp_path):
    rel = make_small_release(tmp_path, 'a' * 40)
    pkg = rel / 'node-py' / 'livestack_node'
    labels = release_labels(pkg)
    assert labels == {'release': 'livestack-' + 'a' * 8, 'release_commit': 'a' * 12}
    assert release_labels(tmp_path / 'no-release') == {}
    # Labels pass the ordinary report validation and appear in the roster (no new top-level report key).
    store = WorkloadStore(tmp_path / 'r.db', handlers={'a.v1'})
    _register_worker(store, 'w1', labels)
    entry = build_roster(store, [])['workers'][0]
    assert entry['labels']['release'] == 'livestack-' + 'a' * 8


def test_publisher_helper_script_local_http_and_module_cli(tmp_path, api):
    import subprocess
    import sys
    script = Path(__file__).resolve().parents[1] / 'scripts' / 'publish-worker-release.py'
    rel = make_small_release(tmp_path / 'pub', '7' * 40)
    local_state = tmp_path / 'local-authority'

    # Publisher helper script --show-pubkey and local state-dir publish.
    pub_out = subprocess.run([sys.executable, str(script), '--state-dir', str(local_state), '--show-pubkey'],
                             capture_output=True, text=True, timeout=30)
    assert pub_out.returncode == 0, pub_out.stderr
    assert len(pub_out.stdout.strip()) == 64

    pub1 = subprocess.run([sys.executable, str(script), '--release-dir', str(rel), '--state-dir', str(local_state)],
                          capture_output=True, text=True, timeout=60)
    assert pub1.returncode == 0, pub1.stderr
    published_local = json.loads(pub1.stdout.strip())
    assert published_local['release'] == rel.name and published_local['commit'] == '7' * 40
    store_local = wr.ReleaseStore(local_state)
    assert store_local.status()['manifest']['bundle_sha256'] == published_local['bundle_sha256']

    # HTTP publish via module CLI with token in a file (never argv or stdout).
    token_file = tmp_path / 'admin-token'
    token_file.write_text('a' * 32)
    env = dict(os.environ)
    proc = subprocess.run([sys.executable, '-m', 'livestack_node.workloads.worker_releases', 'publish',
                           '--release-dir', str(rel), '--authority', api['base'], '--token-file', str(token_file)],
                          capture_output=True, text=True, timeout=60,
                          env=dict(env, PYTHONPATH=str(Path(__file__).resolve().parents[1])), cwd=str(tmp_path))
    assert proc.returncode == 0, proc.stderr + proc.stdout
    http_res = json.loads(proc.stdout.strip())
    assert http_res['status'] == 200 and http_res['bundle_sha256'] == published_local['bundle_sha256']
    assert 'a' * 32 not in proc.stdout and 'a' * 32 not in proc.stderr
    assert api['call']('GET', '/v1/workloads/worker-releases/current')[0] == 200

    # HTTP publish refused with wrong token -> non-zero exit and explicit JSON error, not traceback.
    bad_token_file = tmp_path / 'bad-token'
    bad_token_file.write_text('b' * 32)
    proc_bad = subprocess.run([sys.executable, '-m', 'livestack_node.workloads.worker_releases', 'publish',
                               '--release-dir', str(rel), '--authority', api['base'], '--token-file', str(bad_token_file)],
                              capture_output=True, text=True, timeout=60,
                              env=dict(env, PYTHONPATH=str(Path(__file__).resolve().parents[1])), cwd=str(tmp_path))
    assert proc_bad.returncode == 1
    assert json.loads(proc_bad.stdout.strip())['status'] == 403 or json.loads(proc_bad.stdout.strip())['status'] == 401
