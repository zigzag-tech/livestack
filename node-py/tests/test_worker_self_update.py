"""Worker self-update tests: real temp release dirs/tarballs and real smoke subprocess imports;
command execution (systemctl/launchctl/sc) and winreg sit behind fake runner/registry boundaries.

Never touches a real service, and runs on Python 3.9 as well as 3.12.
"""
import ast
from contextlib import closing
import hashlib
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import stat
import subprocess
import sys
import tarfile
import urllib.error
import urllib.request
from threading import Thread

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from livestack_node.workloads import self_update as su
from livestack_node.workloads import self_update_platform as osp
from livestack_node.workloads import worker_releases as wr
from livestack_node.workloads.client import WorkloadClient
from livestack_node.workloads.host_release import content_hash as tree_content_hash
from livestack_node.workloads.http import Principal, WorkloadServer
from livestack_node.workloads.model import WorkloadError
from livestack_node.workloads.store import WorkloadStore

NODE_PY = Path(__file__).resolve().parents[1]
TOKEN_SECRET = 'tok-' + 's' * 40


def build_real_bundle(root, commit, mutate=None):
    """Copy the REAL livestack_node source tree (stdlib-only worker path) into a release dir and tar it."""
    rel = Path(root) / ('livestack-' + commit[:8])
    pkg = rel / 'node-py' / 'livestack_node'
    shutil.copytree(NODE_PY / 'livestack_node', pkg,
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
    (rel / 'node-py' / 'LICENSE').write_text('test license\n', encoding='utf-8')
    if mutate is not None:
        mutate(rel)
    ch = tree_content_hash(str(rel))
    (rel / 'node-py' / 'RELEASE.json').write_text(json.dumps(dict(commit=commit, content_hash=ch)) + '\n',
                                                encoding='utf-8')
    buf = io.BytesIO()
    wr.build_bundle_tarball(rel, buf)
    tar = buf.getvalue()
    return dict(name=rel.name, commit=commit, dir=rel, tar=tar, sha=hashlib.sha256(tar).hexdigest(),
                size=len(tar), ch=ch, node_py=str(rel / 'node-py'))


@pytest.fixture(scope='module')
def real_bundles(tmp_path_factory):
    root = tmp_path_factory.mktemp('bundles')
    b_a = build_real_bundle(root, '1' * 40, mutate=lambda r: (r / 'node-py/livestack_node/__init__.py').open('a').write('\n# relA\n'))
    b_b = build_real_bundle(root, '2' * 40, mutate=lambda r: (r / 'node-py/livestack_node/__init__.py').open('a').write('\n# relB\n'))
    return {'A': b_a, 'B': b_b}


@pytest.fixture
def signer():
    key = Ed25519PrivateKey.generate()
    pub_hex = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()

    def envelope(manifest, sign_key=None, pub_override=None):
        use_key = sign_key or key
        sig = use_key.sign(wr.canonical_manifest_bytes(manifest)).hex()
        pub = pub_override or (key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex())
        return dict(alg='ed25519', manifest=manifest, signature=sig, public_key=pub)

    def manifest_for(bundle, **extra):
        m = dict(version=1, release=bundle['name'], commit=bundle['commit'], content_hash=bundle['ch'],
                 bundle_sha256=bundle['sha'], bundle_size=bundle['size'],
                 bundle_url=wr.BUNDLE_ROUTE_PREFIX + bundle['sha'], published_at=1000)
        m.update(extra)
        return m

    return dict(key=key, pub=pub_hex, envelope=envelope, manifest_for=manifest_for)


class FakeClient:
    """Worker-token client fake. Asserts self-update only issues GETs (never tries self-drain POST)."""

    def __init__(self, envelope=None, pubkey_hex=None, status_provider=None):
        self.envelope = envelope
        self.pubkey_hex = pubkey_hex
        self.status_provider = status_provider
        self.requests = []

    def request(self, route, body=None):
        self.requests.append((route, body))
        if body is not None:
            raise AssertionError('self-update attempted a POST with a worker token (never allowed)')
        if route == 'worker-releases/current':
            if self.envelope is None:
                raise WorkloadError('worker_release_not_published', 404)
            return json.loads(json.dumps(self.envelope))
        if route == 'worker-releases/pubkey':
            if self.pubkey_hex is None:
                raise WorkloadError('not found', 404)
            return dict(alg='ed25519', public_key=self.pubkey_hex)
        if route == 'worker-releases/worker-status':
            if self.status_provider is None:
                raise WorkloadError('unknown route', 404)
            answer = self.status_provider()
            if isinstance(answer, Exception):
                raise answer
            return json.loads(json.dumps(answer))
        raise WorkloadError('unexpected route ' + route, 404)


class LinuxWorld:
    """Fake user systemd unit tree on disk (base unit + drop-ins sorted in real ASCII order) + fake /proc."""

    def __init__(self, tmp_path, bundles, pub_hex, start='A', with_extra_deps=True):
        self.tmp_path = tmp_path
        self.bundles = bundles
        self.releases = tmp_path / 'releases'
        self.releases.mkdir(parents=True, exist_ok=True)
        shutil.copytree(bundles[start]['dir'], self.releases / bundles[start]['name'])
        self.state_dir = tmp_path / 'worker-state'
        self.state_dir.mkdir()
        self.home = tmp_path / 'home'
        self.unit_dir = self.home / '.config' / 'systemd' / 'user'
        self.unit = 'livestack-workload-worker.service'
        self.unit_dir.mkdir(parents=True)
        self.proc_root = tmp_path / 'proc'
        self.proc_root.mkdir()
        self.unit_file = self.unit_dir / self.unit
        self.unit_file.write_text('[Service]\nExecStart=/usr/bin/python3 -m livestack_node.workloads.worker_service\n')
        start_np = str(self.releases / bundles[start]['name'] / 'node-py')
        extra = str(tmp_path / 'deps-pydantic') if with_extra_deps else None
        py0 = start_np + (':' + extra if extra else '')
        dropin_dir = self.unit_dir / (self.unit + '.d')
        dropin_dir.mkdir(parents=True)
        (dropin_dir / '70-handler-release-registry.conf').write_text(
            '[Service]\nEnvironment=PYTHONPATH=%s\n' % py0)
        self.initial_dropin_70 = (dropin_dir / '70-handler-release-registry.conf').read_text()

        self.svc = dict(pid=1000, active='active', sub='running', running_py=py0,
                        labels={'release': bundles[start]['name'], 'release_commit': bundles[start]['commit'][:12]},
                        boot='boot-0', running_count=0)
        self.restart_count = 0
        self.smoke_calls = []
        self.runner_calls = []
        self.unhealthy_target = False
        self.restart_fails = False
        self.on_restart = None
        self.clock_box = [100000.0]
        self._write_environ(self.svc['pid'], py0)

        su_cfg = dict(enabled=True, update_pubkey=pub_hex, unit=self.unit, unit_dir=str(self.unit_dir),
                      releases_dir=str(self.releases), health_timeout_seconds=20,
                      rollback_health_timeout_seconds=15, health_poll_seconds=1)
        self.cfg = dict(authority='http://127.0.0.1:1', token=TOKEN_SECRET, state_dir=str(self.state_dir),
                        worker='w1', self_update=su_cfg)
        self.config_path = self.state_dir / 'worker.json'
        self.config_path.write_text(json.dumps(self.cfg))

    def _write_environ(self, pid, pythonpath):
        p = self.proc_root / str(pid)
        p.mkdir(parents=True, exist_ok=True)
        (p / 'environ').write_bytes(b'PYTHONPATH=' + pythonpath.encode() + b'\0HOME=/home/u\0')

    def effective_pythonpath_from_files(self):
        py = ''
        m = __import__('re').search(r'^Environment=PYTHONPATH=(.*)$', self.unit_file.read_text(), __import__('re').M)
        if m:
            py = m.group(1).strip()
        dropin_dir = self.unit_dir / (self.unit + '.d')
        for conf in sorted(dropin_dir.glob('*.conf')):  # ASCII codepoint order, as systemd sorts drop-ins
            for line in conf.read_text().splitlines():
                if line.startswith('Environment=PYTHONPATH='):
                    py = line[len('Environment=PYTHONPATH='):].strip('"')
        return py

    def status(self):
        active = self.svc['active'] == 'active'
        return dict(worker='w1', registered=True, ready=active, connected=active,
                    running=self.svc['running_count'], state='running' if self.svc['running_count'] else ('idle' if active else 'offline'),
                    boot=self.svc['boot'], seen=100000.0, last_seen_age_s=1.0 if active else 999.0,
                    labels=dict(self.svc['labels']))

    def runner(self, argv, timeout=60, env=None, cwd=None):
        self.runner_calls.append(list(argv))
        if '-c' in argv[:4]:  # REAL smoke subprocess importing staged worker + input_cache
            self.smoke_calls.append((argv, env))
            done = subprocess.run(argv, capture_output=True, timeout=timeout, env=env, cwd=cwd)
            return done.returncode, done.stdout.decode(), done.stderr.decode()
        assert argv[:2] == ['systemctl', '--user'], argv
        cmd = argv[2]
        if cmd == 'show':
            py = self.effective_pythonpath_from_files()
            props = dict(ActiveState=self.svc['active'], SubState=self.svc['sub'],
                         MainPID=str(self.svc['pid']), Environment='PYTHONPATH=' + py)
            return 0, ''.join('%s=%s\n' % kv for kv in props.items()), ''
        if cmd == 'daemon-reload':
            return 0, '', ''
        if cmd == 'restart':
            assert not (self.state_dir / 'active.json').exists(), 'restarted a worker with active.json present'
            self.restart_count += 1
            if self.restart_fails:
                return 1, '', 'systemd restart failed'
            self.svc['pid'] += 1
            py = self.effective_pythonpath_from_files()
            np = osp.node_py_of(py, ':')
            rel_dir = Path(np).parent
            broken = self.unhealthy_target and rel_dir.name != self.bundles['A']['name']
            if broken:
                self.svc.update(active='failed', sub='failed',
                                labels={'release': self.bundles['A']['name']})
            else:
                meta = json.loads((rel_dir / 'node-py' / 'RELEASE.json').read_text())
                self.svc.update(active='active', sub='running', running_py=py,
                                labels={'release': rel_dir.name, 'release_commit': meta['commit'][:12]},
                                boot='boot-%d' % self.svc['pid'])
                self._write_environ(self.svc['pid'], py)
            if self.on_restart is not None:
                self.on_restart(self)
            return 0, '', ''
        raise AssertionError('unexpected runner argv: %r' % argv)


def make_updater(world, client, bundle_bytes_map, clock_box=None, download_override=None):
    cb = clock_box if clock_box is not None else world.clock_box

    def default_download(bundle_url, dest_path, manifest):
        sha = manifest['bundle_sha256']
        data = bundle_bytes_map[sha]
        Path(dest_path).write_bytes(data)

    def clock():
        return cb[0]

    def sleep(seconds):
        cb[0] += seconds

    u = su.SelfUpdater(world.cfg, world.config_path, client=client, runner=world.runner,
                       clock=clock, monotonic=lambda: cb[0], sleep=sleep,
                       download=download_override or default_download, platform_name='linux',
                       proc_root=world.proc_root, unit_dir=world.unit_dir)
    return u


def stage_env(world):
    world_bundles = {'B_bytes': world.bundles['B']['tar']}
    return {world.bundles['B']['sha']: world.bundles['B']['tar']}


def current_effective_pythonpath(world):
    return LinuxSystemdBackendPropsHelper(world)


def LinuxSystemdBackendPropsHelper(world):
    u = su.SelfUpdater.__new__(su.SelfUpdater)
    b = osp.LinuxSystemdBackend(unit=world.unit, unit_dir=world.unit_dir, runner=world.runner, proc_root=world.proc_root)
    return b.effective_pythonpath()


# ---- happy path, check, retention, smoke hygiene -----------------------------------------------

def test_atomic_switch_health_verify_and_release_dir_pruning_bound(tmp_path, real_bundles, signer):
    world = LinuxWorld(tmp_path, real_bundles, signer['pub'])
    # Seed 5 stale release dirs alongside A so retention must prune down to active + previous + <=1 more.
    for i in range(5):
        stale = world.releases / ('livestack-%08x' % (100 + i))
        stale.mkdir()
        (stale / 'node-py').mkdir()
    m_b = signer['manifest_for'](real_bundles['B'])
    client = FakeClient(signer['envelope'](m_b), pubkey_hex=signer['pub'], status_provider=world.status)
    world.cfg['self_update']['health_timeout_seconds'] = 20

    u = make_updater(world, client, {real_bundles['B']['sha']: real_bundles['B']['tar']})
    # --check changes nothing (no pin file written, no bundle download, no restart).
    chk = u.check()
    assert chk['outcome'] == 'update_available' and chk['up_to_date'] is False
    assert world.restart_count == 0 and not (world.state_dir / 'self-update-pubkey').exists()

    result = u.once()
    assert result['outcome'] == 'updated', result
    assert result['release'] == real_bundles['B']['name'] and result['previous_release'] == real_bundles['A']['name']
    assert world.restart_count == 1

    # Switch went through `~self-update-release.conf`, kept non-release PYTHONPATH entries, and preserved mode/70-dropin.
    managed = world.unit_dir / (world.unit + '.d') / osp.SELF_UPDATE_DROPIN
    assert managed.is_file()
    eff = managed.read_text()
    installed_b_np = str(world.releases / real_bundles['B']['name'] / 'node-py')
    assert installed_b_np in eff and 'deps-pydantic' in eff
    assert (world.unit_dir / (world.unit + '.d') / '70-handler-release-registry.conf').read_text() == world.initial_dropin_70
    assert osp.SELF_UPDATE_DROPIN == '~self-update-release.conf'
    assert '~rollout-release.conf' < osp.SELF_UPDATE_DROPIN and 'zz-self-update-release.conf' < '~rollout-release.conf'

    # Smoke actually ran staged code with -B, PYTHONPATH=<new>/node-py and wrote NO bytecode into immutable dir.
    assert len(world.smoke_calls) == 1
    smoke_argv, smoke_env = world.smoke_calls[0]
    assert smoke_argv[1] == '-B'
    assert smoke_env['PYTHONPATH'].startswith(str(world.releases / '.stage-')) and smoke_env['PYTHONPATH'].endswith('/node-py')
    assert smoke_env['PYTHONDONTWRITEBYTECODE'] == '1'
    assert not list((real_bundles['B']['dir']).rglob('*.pyc'))

    # Retention bound: active B + previous A + at most 1 other = <=3 release dirs; active/previous survive.
    live_dirs = sorted(p.name for p in world.releases.iterdir() if p.is_dir() and p.name.startswith('livestack-'))
    assert len(live_dirs) <= su.MAX_LOCAL_RELEASES and len(live_dirs) >= 2
    assert real_bundles['B']['name'] in live_dirs and real_bundles['A']['name'] in live_dirs
    assert not list(world.releases.glob('.stage-*'))

    state_raw = (world.state_dir / 'self-update-state.json').read_bytes()
    assert len(state_raw) <= 65536 and TOKEN_SECRET.encode() not in state_raw
    state = json.loads(state_raw)
    assert state['pending'] is None and state['installed_bundle_sha256'] == real_bundles['B']['sha']

    # A subsequent tick sees the running release is current and does NOT restart again.
    result2 = u.once()
    assert result2['outcome'] == 'up_to_date' and world.restart_count == 1


def test_no_published_release_is_named_status_not_failure(tmp_path, real_bundles, signer):
    world = LinuxWorld(tmp_path, real_bundles, signer['pub'])
    client = FakeClient(None, pubkey_hex=signer['pub'])
    u = make_updater(world, client, {})
    result = u.once()
    assert result['outcome'] == 'no_release_published' and su._exit_code(result) == 0
    assert world.restart_count == 0


# ---- signature / pin / TOFU ---------------------------------------------------------------------

def test_bad_signature_and_tampered_manifest_refused_before_download(tmp_path, real_bundles, signer):
    world = LinuxWorld(tmp_path, real_bundles, signer['pub'])
    m_b = signer['manifest_for'](real_bundles['B'])
    wrong_key = Ed25519PrivateKey.generate()
    env = signer['envelope'](m_b, sign_key=wrong_key, pub_override=signer['pub'])  # wrong signer key
    downloaded = []
    u = make_updater(world, FakeClient(env, signer['pub'], world.status), {},
                     download_override=lambda *a: downloaded.append(a))
    with pytest.raises(su.SelfUpdateError, match='signature'):
        u.once()
    assert downloaded == [] and world.restart_count == 0 and world.smoke_calls == []

    # Tampered commit after signing fails signature verification too.
    env2 = signer['envelope'](m_b)
    env2['manifest'] = dict(env2['manifest'], release='livestack-33333333')
    u2 = make_updater(world, FakeClient(env2, signer['pub'], world.status), {})
    with pytest.raises(su.SelfUpdateError, match='signature'):
        u2.once()
    assert world.restart_count == 0


def test_pin_required_by_default_tofu_pins_once_and_pin_mismatch_fails_closed(tmp_path, real_bundles, signer):
    world = LinuxWorld(tmp_path, real_bundles, signer['pub'])
    m_b = signer['manifest_for'](real_bundles['B'])
    env = signer['envelope'](m_b)

    del world.cfg['self_update']['update_pubkey']
    client = FakeClient(env, signer['pub'], world.status)
    u = make_updater(world, client, {real_bundles['B']['sha']: real_bundles['B']['tar']})
    with pytest.raises(su.SelfUpdateError, match='pubkey_not_pinned'):
        u.once()
    assert not (world.state_dir / 'self-update-pubkey').exists() and world.restart_count == 0

    # TOFU only with explicit opt-in: pins key file once (0600) and verifies bundle with it.
    world.cfg['self_update']['trust_on_first_use'] = True
    u_tofu = make_updater(world, client, {real_bundles['B']['sha']: real_bundles['B']['tar']})
    assert u_tofu.once()['outcome'] == 'updated'
    pin_file = world.state_dir / 'self-update-pubkey'
    assert pin_file.read_text().strip() == signer['pub']
    if os.name != 'nt':
        assert stat.S_IMODE(pin_file.stat().st_mode) == 0o600

    # Config pin disagreeing with an existing pin file fails closed, never silently rotates trust.
    other = Ed25519PrivateKey.generate().public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    world.cfg['self_update']['update_pubkey'] = other
    u_mismatch = make_updater(world, client, {real_bundles['B']['sha']: real_bundles['B']['tar']})
    with pytest.raises(su.SelfUpdateError, match='pubkey_pin_mismatch'):
        u_mismatch.once()


# ---- download size/hash, URL redirect guard, tar traversal/symlink ---------------------------------

def test_bundle_sha256_and_size_mismatch_refused_before_staging(tmp_path, real_bundles, signer):
    world = LinuxWorld(tmp_path, real_bundles, signer['pub'])
    m_b = signer['manifest_for'](real_bundles['B'])
    client = FakeClient(signer['envelope'](m_b), signer['pub'], world.status)
    # Correct byte length but wrong sha256 bytes.
    corrupt = b'X' * real_bundles['B']['size']
    with pytest.raises(su.SelfUpdateError, match='bundle_sha256_mismatch'):
        make_updater(world, client, {}, download_override=lambda url, dest, m: Path(dest).write_bytes(corrupt)).once()
    assert world.restart_count == 0 and not list(world.releases.glob('.stage-*'))
    assert not (world.releases / real_bundles['B']['name']).exists()

    # Truncated body (size mismatch) refused before extraction.
    with pytest.raises(su.SelfUpdateError, match='bundle_size_mismatch'):
        make_updater(world, client, {}, download_override=lambda url, dest, m: Path(dest).write_bytes(b'xx')).once()
    assert world.restart_count == 0


def test_bundle_url_cannot_redirect_token_to_arbitrary_host(real_bundles):
    m = dict(version=1, release=real_bundles['B']['name'], commit=real_bundles['B']['commit'],
             content_hash=real_bundles['B']['ch'], bundle_sha256=real_bundles['B']['sha'],
             bundle_size=real_bundles['B']['size'], bundle_url='https://attacker.example/steal')
    with pytest.raises(WorkloadError):
        wr.validate_manifest(m)
    m['bundle_url'] = '//attacker.example/x'
    with pytest.raises(WorkloadError):
        wr.validate_manifest(m)


def _tar_with_member(member, data=b'x'):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tar:
        if member.isdir():
            tar.addfile(member)
        else:
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return buf.getvalue()


@pytest.mark.parametrize('kind', ['dotdot', 'absolute', 'backslash', 'symlink', 'hardlink', 'fifo'])
def test_malicious_tar_members_refused_and_nothing_written_outside_staging(tmp_path, kind):
    tar_bytes_path = tmp_path / 'evil.tar.gz'
    member = tarfile.TarInfo('node-py/evil.txt')
    if kind == 'dotdot':
        member.name = 'node-py/../../escaped.txt'
    elif kind == 'absolute':
        member.name = '/tmp/evil-absolute-livestack.txt'
    elif kind == 'backslash':
        member.name = 'node-py/..\\escaped-bs.txt'
    elif kind == 'symlink':
        member.type = tarfile.SYMTYPE
        member.linkname = '/etc/passwd'
    elif kind == 'hardlink':
        member.type = tarfile.LNKTYPE
        member.linkname = '/etc/passwd'
    elif kind == 'fifo':
        member.type = tarfile.FIFOTYPE
    tar_bytes_path.write_bytes(_tar_with_member(member))

    staging = tmp_path / 'staging'
    with pytest.raises(WorkloadError):
        wr.extract_release_tarball(str(tar_bytes_path), str(staging))
    assert not (tmp_path / 'escaped.txt').exists()
    assert not Path('/tmp/evil-absolute-livestack.txt').exists()


def test_traversal_bundle_via_updater_never_switches(tmp_path, real_bundles, signer):
    world = LinuxWorld(tmp_path, real_bundles, signer['pub'])
    evil_tar_path = tmp_path / 'evil-bundle.tar.gz'
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tar:
        info = tarfile.TarInfo('node-py/../escape.py')
        data = b'ESCAPE = True\n'
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    raw = buf.getvalue()
    evil_tar_path.write_bytes(raw)
    m = dict(version=1, release=real_bundles['B']['name'], commit=real_bundles['B']['commit'],
             content_hash='0' * 64, bundle_sha256=hashlib.sha256(raw).hexdigest(), bundle_size=len(raw),
             bundle_url=wr.BUNDLE_ROUTE_PREFIX + hashlib.sha256(raw).hexdigest())
    env = signer['envelope'](m)
    u = make_updater(world, FakeClient(env, signer['pub'], world.status), {},
                     download_override=lambda url, dest, mm: Path(dest).write_bytes(raw))
    with pytest.raises(su.SelfUpdateError):
        u.once()
    assert world.restart_count == 0 and not (tmp_path / 'escape.py').exists()
    assert not list(world.releases.glob('.stage-*'))


# ---- smoke failure before switch -----------------------------------------------------------------

def test_smoke_failure_deletes_staging_records_bounded_failure_and_never_switches(tmp_path, real_bundles, signer):
    def break_input_cache(rel):
        (rel / 'node-py' / 'livestack_node' / 'workloads' / 'input_cache.py').write_text(
            'import module_that_does_not_exist_livestack_test\n', encoding='utf-8')

    bad = build_real_bundle(tmp_path / 'bad-src', '5' * 40, mutate=break_input_cache)
    assert bad['ch'] != real_bundles['B']['ch']
    world = LinuxWorld(tmp_path, real_bundles, signer['pub'])
    m = signer['manifest_for'](bad)
    u = make_updater(world, FakeClient(signer['envelope'](m), signer['pub'], world.status),
                     {bad['sha']: bad['tar']})

    with pytest.raises(su.SelfUpdateError, match='smoke_failed'):
        u.once()
    assert world.restart_count == 0 and world.smoke_calls  # smoke really ran and failed
    assert not list(world.releases.glob('.stage-*')), 'failed staging dir not cleaned up'
    assert not (world.releases / bad['name']).exists()
    managed = world.unit_dir / (world.unit + '.d') / osp.SELF_UPDATE_DROPIN
    assert not managed.exists()
    state_path = world.state_dir / 'self-update-state.json'
    assert state_path.stat().st_size <= 65536
    state = json.loads(state_path.read_text())
    assert state['last_outcome'] == 'failed' and bad['commit'] in state['rejected']
    assert TOKEN_SECRET not in state_path.read_text()

    # Within retry_after backoff the failed commit is deferred (exit 0) without re-running smoke.
    u2 = make_updater(world, FakeClient(signer['envelope'](m), signer['pub'], world.status),
                      {bad['sha']: bad['tar']})
    r2 = u2.once()
    assert r2['outcome'] == 'deferred' and r2['deferred'] == 'release_recently_failed'
    assert len(world.smoke_calls) == 1 and su._exit_code(r2) == 0


# ---- idle deferral and lock semantics -------------------------------------------------------------

def test_busy_worker_defers_with_explicit_worker_busy_status_and_never_restarts(tmp_path, real_bundles, signer):
    world = LinuxWorld(tmp_path, real_bundles, signer['pub'])
    m_b = signer['manifest_for'](real_bundles['B'])
    client = FakeClient(signer['envelope'](m_b), signer['pub'], world.status)
    # Local active.json journal present -> busy.
    (world.state_dir / 'active.json').write_text(json.dumps(dict(phase='running')))
    u = make_updater(world, client, {real_bundles['B']['sha']: real_bundles['B']['tar']})
    result = u.once()
    assert result == {'outcome': 'deferred', 'deferred': 'worker_busy', 'reason': 'active_journal_present'}
    assert su._exit_code(result) == 0 and world.restart_count == 0 and world.smoke_calls == []
    saved = json.loads((world.state_dir / 'self-update-state.json').read_text())
    assert saved['last_deferred'] == 'worker_busy' and saved['last_outcome'] == 'deferred'

    # No local file, but authority sees a running attempt -> busy too.
    (world.state_dir / 'active.json').unlink()
    world.svc['running_count'] = 1
    r2 = u.once()
    assert r2['outcome'] == 'deferred' and r2['deferred'] == 'worker_busy' and world.restart_count == 0
    world.svc['running_count'] = 0

    # Unknown authority status (network unreachable) is NOT treated as idle.
    def broken_status():
        raise WorkloadError('authority unreachable', 503)
    client2 = FakeClient(signer['envelope'](m_b), signer['pub'], broken_status)
    r3 = make_updater(world, client2, {real_bundles['B']['sha']: real_bundles['B']['tar']}).once()
    assert r3['outcome'] == 'deferred' and r3['deferred'] == 'idle_unknown_authority_unreachable'
    assert world.restart_count == 0


def test_lock_never_steals_live_owner_and_steals_dead_pid_and_stale_ownerless(tmp_path, real_bundles, signer):
    world = LinuxWorld(tmp_path, real_bundles, signer['pub'])
    lock_path = world.state_dir / 'self-update.lock'
    m_b = signer['manifest_for'](real_bundles['B'])
    client = FakeClient(signer['envelope'](m_b), signer['pub'], world.status)
    u = make_updater(world, client, {real_bundles['B']['sha']: real_bundles['B']['tar']})

    # Live owner: never stolen.
    lock_path.write_text(json.dumps(dict(pid=os.getpid(), at=1000)))
    r = u.once()
    assert r['outcome'] == 'deferred' and r['deferred'] == 'lock_held'
    assert json.loads(lock_path.read_text())['pid'] == os.getpid() and world.restart_count == 0

    # Dead owner PID: a reaped child process PID is genuinely dead and has been recycled-safe.
    proc = subprocess.Popen(['true'])
    proc.wait()
    assert not su.pid_alive(proc.pid)
    lock_path.write_text(json.dumps(dict(pid=proc.pid, at=1000)))
    r2 = u.once()
    assert r2['outcome'] == 'updated'
    assert not lock_path.exists(), 'our own lock removed on release after stealing dead owner lock'

    # Stale ownerless/corrupt lock older than stale window is reclaimed.
    lock_path.write_text('not json')
    os.utime(str(lock_path), (1000, 1000))
    lock = su.UpdateLock(lock_path, ownerless_stale_s=60, clock=lambda: 10000.0)
    with lock:
        assert lock_path.exists()
    assert not lock_path.exists()


# ---- health failure -> automatic rollback, pending resume ------------------------------------------

def test_failed_health_rolls_back_pointer_restarts_and_records_rolled_back(tmp_path, real_bundles, signer):
    world = LinuxWorld(tmp_path, real_bundles, signer['pub'])
    world.unhealthy_target = True
    m_b = signer['manifest_for'](real_bundles['B'])
    client = FakeClient(signer['envelope'](m_b), signer['pub'], world.status)
    u = make_updater(world, client, {real_bundles['B']['sha']: real_bundles['B']['tar']})
    result = u.once()
    assert result['outcome'] == 'rolled_back', result
    assert result['restored_release'] == real_bundles['A']['name'] and su._exit_code(result) == 1
    assert world.restart_count == 2  # forward switch restart + rollback restart
    # Previous pointer restored (self-update drop-in absent again, 70 drop-in's original PYTHONPATH effective).
    assert not (world.unit_dir / (world.unit + '.d') / osp.SELF_UPDATE_DROPIN).exists()
    assert str(world.releases / real_bundles['A']['name'] / 'node-py') in world.effective_pythonpath_from_files()
    assert world.svc['labels']['release'] == real_bundles['A']['name'] and world.svc['active'] == 'active'
    state = json.loads((world.state_dir / 'self-update-state.json').read_text())
    assert state['last_outcome'] == 'rolled_back' and state['pending'] is None
    assert real_bundles['B']['commit'] in state['rejected']


def test_rollback_failure_is_loud_and_needs_operator(tmp_path, real_bundles, signer):
    world = LinuxWorld(tmp_path, real_bundles, signer['pub'])
    world.unhealthy_target = True
    m_b = signer['manifest_for'](real_bundles['B'])
    client = FakeClient(signer['envelope'](m_b), signer['pub'], world.status)
    u = make_updater(world, client, {real_bundles['B']['sha']: real_bundles['B']['tar']})

    orig_restore = world.runner

    def runner_always_fails_after_switch(argv, timeout=60, env=None, cwd=None):
        if '-c' in argv[:4]:
            return orig_restore(argv, timeout=timeout, env=env, cwd=cwd)
        if argv[:3] == ['systemctl', '--user', 'restart'] and world.restart_count >= 1:
            return 1, '', 'cannot restart at all'
        return orig_restore(argv, timeout=timeout, env=env, cwd=cwd)

    u.runner = runner_always_fails_after_switch
    u.backend.runner = runner_always_fails_after_switch
    result = u.once()
    assert result['outcome'] == 'rollback_failed' and su._exit_code(result) == 1
    state = json.loads((world.state_dir / 'self-update-state.json').read_text())
    assert state['needs_operator'] is True and state['last_outcome'] == 'rollback_failed'


def test_interrupted_updater_resumes_pending_verify_without_second_switch(tmp_path, real_bundles, signer):
    world = LinuxWorld(tmp_path, real_bundles, signer['pub'])
    m_b = signer['manifest_for'](real_bundles['B'])
    client = FakeClient(signer['envelope'](m_b), signer['pub'], world.status)
    cb = world.clock_box
    healthy_now = [False]

    def slow_status():
        st = world.status()
        if not healthy_now[0]:
            st.update(ready=False, connected=False)
        return st

    client.status_provider = slow_status

    def dying_sleep(seconds):
        cb[0] += seconds
        healthy_now[0] = True
        raise RuntimeError('simulated updater process kill during verify')

    u1 = su.SelfUpdater(world.cfg, world.config_path, client=client, runner=world.runner,
                        clock=lambda: cb[0], sleep=dying_sleep,
                        download=lambda url, dest, m: Path(dest).write_bytes(real_bundles['B']['tar']),
                        platform_name='linux', proc_root=world.proc_root, unit_dir=world.unit_dir)
    with pytest.raises(RuntimeError, match='simulated updater'):
        u1.once()
    saved = json.loads((world.state_dir / 'self-update-state.json').read_text())
    assert saved['pending'] and saved['pending']['release'] == real_bundles['B']['name']
    assert world.restart_count == 1

    # Next timer tick finds pending, verifies already-running new worker, and finishes without switching again.
    u2 = make_updater(world, client, {real_bundles['B']['sha']: real_bundles['B']['tar']})
    r = u2.once()
    assert r['outcome'] == 'updated' and r.get('recovered_pending') is True
    assert world.restart_count == 1
    assert json.loads((world.state_dir / 'self-update-state.json').read_text())['pending'] is None


# ---- reconciler interaction ------------------------------------------------------------------------

def test_reconciler_dropin_defers_unless_override(tmp_path, real_bundles, signer):
    world = LinuxWorld(tmp_path, real_bundles, signer['pub'])
    roll_dropin = world.unit_dir / (world.unit + '.d') / osp.RECONCILER_DROPIN
    roll_dropin.write_text('[Service]\nEnvironment=PYTHONPATH=%s\n' % real_bundles['A']['node_py'])
    m_b = signer['manifest_for'](real_bundles['B'])
    client = FakeClient(signer['envelope'](m_b), signer['pub'], world.status)
    u = make_updater(world, client, {real_bundles['B']['sha']: real_bundles['B']['tar']})
    r = u.once()
    assert r['outcome'] == 'deferred' and r['deferred'] == 'reconciler_managed' and world.restart_count == 0

    world.cfg['self_update']['override_reconciler'] = True
    r2 = u.once()
    assert r2['outcome'] == 'updated' and world.restart_count == 1
    assert str(world.releases / real_bundles['B']['name'] / 'node-py') in world.effective_pythonpath_from_files()


# ---- macOS launchd --------------------------------------------------------------------------------

class DarwinSim:
    def __init__(self, world_like_cfg_dir, label, plist_path, initial_node_py):
        self.label = label
        self.plist_path = Path(plist_path)
        self.uid = 501
        self.loaded = True
        self.pid = 2000
        self.running_py = initial_node_py
        self.bootout_calls = 0
        self.bootstrap_calls = 0
        self.fail_bootstrap = False

    def runner(self, argv, timeout=60, env=None, cwd=None):
        if '-c' in argv[:4]:
            done = subprocess.run(argv, capture_output=True, timeout=timeout, env=env, cwd=cwd)
            return done.returncode, done.stdout.decode(), done.stderr.decode()
        assert argv[0] == 'launchctl' and 'kickstart' not in argv, argv
        if argv[1] == 'bootout':
            self.loaded = False
            self.bootout_calls += 1
            return 0, '', ''
        if argv[1] == 'bootstrap':
            self.bootstrap_calls += 1
            if self.fail_bootstrap:
                return 5, '', 'bootstrap failed'
            self.loaded = True
            self.pid += 1
            data = plistlib.loads(self.plist_path.read_bytes())
            self.running_py = data['EnvironmentVariables']['PYTHONPATH']
            return 0, '', ''
        if argv[1] == 'print':
            if not self.loaded:
                return 113, '', 'Could not find service'
            return 0, 'state = running\n\tpid = %d\n' % self.pid, ''
        raise AssertionError(argv)


def test_macos_launchd_plist_update_bootout_bootstrap_and_health_rollback(tmp_path, real_bundles, signer):
    label = 'io.livestack.yakgrid-worker.test'
    plist_path = tmp_path / 'Library' / 'LaunchAgents' / (label + '.plist')
    plist_path.parent.mkdir(parents=True)
    original_plist = dict(Label=label, ProgramArguments=['/usr/bin/python3', '-m', 'livestack_node.workloads.worker_service'],
                          EnvironmentVariables={'PYTHONPATH': real_bundles['A']['node_py'],
                                                'PYTHONDONTWRITEBYTECODE': '1'})
    plist_path.write_bytes(plistlib.dumps(original_plist))
    sim = DarwinSim(tmp_path, label, plist_path, real_bundles['A']['node_py'])

    state_dir = tmp_path / 'state-mac'
    state_dir.mkdir()
    cfg = dict(authority='http://127.0.0.1:1', token=TOKEN_SECRET, state_dir=str(state_dir),
               self_update=dict(enabled=True, update_pubkey=signer['pub'], launchd_label=label,
                                plist=str(plist_path), releases_dir=str(tmp_path / 'mac-releases'),
                                health_timeout_seconds=10, rollback_health_timeout_seconds=10,
                                health_poll_seconds=1))
    cb = [500000.0]

    def make_d_client():
        def status():
            active = sim.loaded
            data = plistlib.loads(plist_path.read_bytes())
            py = data['EnvironmentVariables']['PYTHONPATH']
            rel_dir = Path(osp.node_py_of(py, ':') or '/tmp').parent
            labels = {'release': rel_dir.name} if active and rel_dir.name.startswith('livestack-') else {}
            return dict(worker='w1', registered=True, ready=active, connected=active, running=0,
                        state='idle', boot='boot-mac-%d' % sim.pid, last_seen_age_s=1.0, labels=labels)
        return FakeClient(signer['envelope'](signer['manifest_for'](real_bundles['B'])), signer['pub'], status)

    backend = osp.DarwinLaunchdBackend(label=label, plist_path=plist_path, runner=sim.runner, uid=501)
    u = su.SelfUpdater(cfg, plist_path.with_name('w.json'), backend=backend, client=make_d_client(),
                       runner=sim.runner, clock=lambda: cb[0], sleep=lambda s: cb.__setitem__(0, cb[0] + s),
                       download=lambda url, dest, m: Path(dest).write_bytes(real_bundles['B']['tar']),
                       platform_name='darwin')
    r = u.once()
    assert r['outcome'] == 'updated', r
    assert sim.bootout_calls == 1 and sim.bootstrap_calls == 1
    new_plist = plistlib.loads(plist_path.read_bytes())
    assert new_plist['EnvironmentVariables']['PYTHONPATH'] == str(tmp_path / 'mac-releases' / real_bundles['B']['name'] / 'node-py')
    assert new_plist['EnvironmentVariables']['PYTHONDONTWRITEBYTECODE'] == '1'
    assert new_plist['ProgramArguments'] == original_plist['ProgramArguments']

    # Now publish a release whose launchd bootstrap fails health (we force health to fail via client labels)
    # and confirm plist is restored byte-content-equivalent to pre-switch dict.
    bad_target_client = make_d_client()

    def bad_status():
        # Worker never comes up healthy on the new release
        return dict(worker='w1', registered=False, ready=False, connected=False, running=0, labels={})

    bad_target_client.status_provider = bad_status
    # Fresh A->B where health fails on B and passes once A is restored:
    (plist_path).write_bytes(plistlib.dumps(original_plist))
    sim.loaded = True
    sim.pid = 3000
    sim.running_py = real_bundles['A']['node_py']
    cb[0] += 100000
    u.state.save({})
    u._status_mode = None
    u2_client = make_d_client()

    def fail_on_b():
        # Healthy only when running A's release label
        if sim.running_py.endswith('livestack-' + '1' * 8 + '/node-py'):
            return dict(worker='w1', registered=True, ready=True, connected=True, running=0,
                        boot='b', last_seen_age_s=1.0, labels={'release': real_bundles['A']['name']})
        return dict(worker='w1', registered=True, ready=False, connected=False, running=0, labels={})

    u2_client.status_provider = fail_on_b
    u2 = su.SelfUpdater(dict(cfg, self_update=dict(cfg['self_update'], health_timeout_seconds=10)),
                        cfg and plist_path.with_name('w.json'), backend=backend, client=u2_client,
                        runner=sim.runner, clock=lambda: cb[0], sleep=lambda s: cb.__setitem__(0, cb[0] + s),
                        download=lambda url, dest, m: Path(dest).write_bytes(real_bundles['B']['tar']),
                        platform_name='darwin')
    rb = u2.once()
    assert rb['outcome'] == 'rolled_back', rb
    restored_plist = plistlib.loads(plist_path.read_bytes())
    assert restored_plist == original_plist
    assert sim.bootstrap_calls == 3 and sim.bootout_calls == 3  # leg1: 1 switch; leg2: 1 switch + 1 rollback restart


# ---- Windows SCM: fake winreg + fake sc.exe + real config JSON on disk -----------------------------

class FakeWinreg:
    HKEY_LOCAL_MACHINE = 0x80000002
    REG_MULTI_SZ = 7
    KEY_READ = 0x20019
    KEY_SET_VALUE = 0x0002
    KEY_QUERY_VALUE = 0x0001
    KEY_WOW64_64KEY = 0x100

    def __init__(self, worker_env, verifier_env=None):
        self.by_service = {'LivestackWorkloadWorker': {'Environment': (list(worker_env), self.REG_MULTI_SZ)}}
        if verifier_env is not None:
            self.by_service['LivestackCompilationVerifier'] = {
                'Environment': (list(verifier_env), self.REG_MULTI_SZ)}
        self.set_calls = []

    @property
    def values(self):
        return self.by_service['LivestackWorkloadWorker']

    def OpenKey(self, root, subkey, reserved=0, access=0):
        assert root == self.HKEY_LOCAL_MACHINE and 'CurrentControlSet' in subkey, subkey
        return ('svc-key', subkey.split('\\')[-1])

    def QueryValueEx(self, key, name):
        _tag, svc = key
        vals = self.by_service.get(svc, {})
        if name not in vals:
            raise FileNotFoundError(name)
        return vals[name]

    def SetValueEx(self, key, name, reserved, kind, value):
        _tag, svc = key
        assert kind == self.REG_MULTI_SZ and isinstance(value, list), (kind, type(value))
        self.set_calls.append((svc, name, list(value), kind))
        self.by_service.setdefault(svc, {})[name] = (list(value), kind)

    def CloseKey(self, key):
        pass


class WinScmSim:
    """Multi-service SCM fake: tracks per-service state/PYTHONPATH, exact stop/start order and failures."""

    def __init__(self, reg, worker_name='LivestackWorkloadWorker',
                 verifier_name='LivestackCompilationVerifier', verifier_installed=True):
        self.reg = reg
        self.worker_name = worker_name
        self.verifier_name = verifier_name
        self.verifier_installed = verifier_installed
        self.services = {worker_name: dict(state='RUNNING', pid=500, labels={}, running_py='')}
        if verifier_installed:
            self.services[verifier_name] = dict(state='RUNNING', pid=600, labels={}, running_py='')
        self.order = []              # only ('stop'|'start', service) entries in execution order
        self.calls = []
        self.fail_on_b = False
        self.fail_on_a_too = False
        self.b_node_py = None
        self.fail_verifier_start = False
        self.crash_verifier_on_nodepy = None
        self._v_started = False
        self._v_queries = 0

    @property
    def state(self):
        return self.services[self.worker_name]['state']

    @state.setter
    def state(self, value):
        self.services[self.worker_name]['state'] = value

    @property
    def labels(self):
        return self.services[self.worker_name]['labels']

    @labels.setter
    def labels(self, value):
        self.services[self.worker_name]['labels'] = dict(value)

    @property
    def pid(self):
        return self.services[self.worker_name]['pid']

    def _py_of(self, svc):
        entries = self.reg.by_service[svc]['Environment'][0]
        return [e.split('=', 1)[1] for e in entries if e.upper().startswith('PYTHONPATH=')][-1]

    def runner(self, argv, timeout=60, env=None, cwd=None):
        if '-c' in argv[:4]:
            done = subprocess.run(argv, capture_output=True, timeout=timeout, env=env, cwd=cwd)
            return done.returncode, done.stdout.decode(), done.stderr.decode()
        self.calls.append(list(argv))
        assert argv[0] == 'sc.exe', argv
        svc = argv[2]
        if argv[1] == 'query':
            if svc not in self.services:
                return 1060, 'The specified service does not exist as an installed service.', ''
            st = self.services[svc]['state']
            if svc == self.verifier_name and self._v_started:
                self._v_queries += 1
                if (self.crash_verifier_on_nodepy and self._v_queries > 1 and
                        self.crash_verifier_on_nodepy in self.services[svc]['running_py']):
                    return 0, 'STATE : 1  STOPPED\n', ''
            if st == 'RUNNING':
                return 0, 'STATE : 4  RUNNING\n', ''
            return 0, 'STATE : 1  STOPPED\n', ''
        if argv[1] == 'stop':
            self.order.append(('stop', svc))
            if svc in self.services:
                self.services[svc]['state'] = 'STOPPED'
            return 0, 'STOPPED', ''
        if argv[1] == 'start':
            self.order.append(('start', svc))
            if svc not in self.services:
                return 1060, '', 'service missing'
            py_val = self._py_of(svc)
            self.services[svc]['running_py'] = py_val
            cur_np = osp.node_py_of(py_val, ';')
            cur_str = str(cur_np) if cur_np else ''
            rel_dir = Path(cur_str).parent
            self.services[svc]['labels'] = {'release': rel_dir.name}
            if svc == self.worker_name and ((self.fail_on_a_too and self.b_node_py not in cur_str) or
                                             (self.fail_on_b and self.b_node_py in cur_str)):
                self.services[svc]['state'] = 'FAILED'
                return 0, 'FAILED to start health', ''
            self.services[svc]['state'] = 'RUNNING'
            self.services[svc]['pid'] += 1
            if svc == self.verifier_name and self.fail_verifier_start:
                self.services[svc]['state'] = 'START_PENDING'
                return 1, '', 'verifier failed to start'
            if svc == self.verifier_name:
                self._v_started = True
                self._v_queries = 0
            return 0, 'STARTED', ''
        raise AssertionError(argv)


def _setup_win_world(tmp_path, real_bundles, signer, verifier_installed=True, extra_su=None):
    a_rel_dir = tmp_path / 'win-releases' / real_bundles['A']['name']
    shutil.copytree(real_bundles['A']['dir'], a_rel_dir)
    a_np = str(a_rel_dir / 'node-py')
    reg = FakeWinreg(['PYTHONPATH=' + a_np, 'PYTHONDONTWRITEBYTECODE=1'],
                     verifier_env=['PYTHONPATH=' + a_np, 'PYTHONDONTWRITEBYTECODE=1'] if verifier_installed else None)
    sim = WinScmSim(reg, verifier_installed=verifier_installed)
    sim.labels = {'release': real_bundles['A']['name']}
    for name in sim.services:
        sim.services[name]['running_py'] = a_np

    config_file = tmp_path / 'win-config' / 'xc-win-1-native.json'
    config_file.parent.mkdir(parents=True)
    probe_argv = ['python.exe', a_np + '/livestack_node/workloads/probe.py']
    original_cfg = dict(handlers={'yakgrid.probe.v1': {'argv': probe_argv, 'max_seconds': 60}},
                        labels={'release': real_bundles['A']['name'], 'os': 'windows'},
                        state_dir=str(tmp_path / 'win-state'), token=TOKEN_SECRET)
    config_file.write_text(json.dumps(original_cfg, indent=2))
    # Verifier JSON config (journal/pipe/token) must NEVER be touched by self-update.
    verifier_cfg_file = tmp_path / 'ProgramData' / 'livestack' / 'w1-verifier.json'
    verifier_cfg_file.parent.mkdir(parents=True)
    verifier_cfg_bytes = json.dumps({'worker': 'w1', 'journal': str(tmp_path / 'win-state' / 'active.json'),
                                     'pipe': '\\\\.\\pipe\\livestack-compilation-w1', 'token': 'verifier-token-secret'}, indent=1).encode()
    verifier_cfg_file.write_bytes(verifier_cfg_bytes)

    su_cfg = dict(enabled=True, update_pubkey=signer['pub'], service_name='LivestackWorkloadWorker',
                  releases_dir=str(tmp_path / 'win-releases'), health_timeout_seconds=10,
                  rollback_health_timeout_seconds=10, health_poll_seconds=1)
    if extra_su:
        su_cfg.update(extra_su)
    cfg = dict(authority='http://127.0.0.1:1', token=TOKEN_SECRET, state_dir=str(tmp_path / 'win-state'),
               self_update=su_cfg)
    Path(cfg['state_dir']).mkdir(parents=True, exist_ok=True)
    backend = osp.WindowsScmBackend(service_name='LivestackWorkloadWorker',
                                    verifier_service_name=su_cfg.get('verifier_service_name', 'LivestackCompilationVerifier'),
                                    runner=sim.runner, registry=reg, sleep=lambda s: None)
    cb = [1000.0]

    def status():
        running = sim.state == 'RUNNING'
        return dict(worker='w1', registered=True, ready=running, connected=running, running=0,
                    state='idle' if running else 'offline', labels=dict(sim.labels), boot='b%d' % sim.pid,
                    last_seen_age_s=1.0 if running else 999)

    def make_u(bundle, client_status=None):
        b = bundle if isinstance(bundle, dict) else real_bundles['B']
        env = signer['envelope'](signer['manifest_for'](b))
        return su.SelfUpdater(cfg, config_file, backend=backend,
                              client=FakeClient(env, signer['pub'], client_status or status),
                              runner=sim.runner, clock=lambda: cb[0],
                              sleep=lambda s: cb.__setitem__(0, cb[0] + s),
                              download=lambda url, dest, m: Path(dest).write_bytes(b['tar']),
                              platform_name='windows')

    return dict(reg=reg, sim=sim, config_file=config_file, original_cfg=original_cfg, cfg=cfg,
                backend=backend, make_u=make_u, verifier_cfg_file=verifier_cfg_file,
                verifier_cfg_bytes=verifier_cfg_bytes, a_np=a_np, cb=cb)


def test_windows_scm_switch_updates_registry_probe_argv_and_rolls_back(tmp_path, real_bundles, signer):
    w = _setup_win_world(tmp_path, real_bundles, signer)
    reg, sim, config_file = w['reg'], w['sim'], w['config_file']
    r = w['make_u'](real_bundles['B']).once()
    assert r['outcome'] == 'updated', r

    a_np = w['a_np']
    b_np = str(tmp_path / 'win-releases' / real_bundles['B']['name'] / 'node-py')
    assert 'PYTHONDONTWRITEBYTECODE=1' in reg.values['Environment'][0]
    assert 'PYTHONPATH=' + b_np in reg.values['Environment'][0]
    # Verifier service PYTHONPATH co-switched to the SAME release node-py, other env entries preserved.
    v_env = reg.by_service['LivestackCompilationVerifier']['Environment'][0]
    assert 'PYTHONPATH=' + b_np in v_env and 'PYTHONDONTWRITEBYTECODE=1' in v_env
    new_cfg = json.loads(config_file.read_text())
    assert new_cfg['handlers']['yakgrid.probe.v1']['argv'][1] == b_np + '/livestack_node/workloads/probe.py'
    assert new_cfg['labels']['release'] == real_bundles['B']['name']
    assert w['verifier_cfg_file'].read_bytes() == w['verifier_cfg_bytes'], 'verifier config JSON modified'

    expected_seq = [('stop', 'LivestackWorkloadWorker'), ('stop', 'LivestackCompilationVerifier'),
                    ('start', 'LivestackCompilationVerifier'), ('start', 'LivestackWorkloadWorker')]
    assert sim.order == expected_seq

    # Second leg: a release C that fails worker health -> rollback restores BOTH registry envs and config.
    cfg_c = build_real_bundle(tmp_path / 'win-c', '3' * 40)
    reg.values['Environment'] = (['PYTHONPATH=' + a_np, 'PYTHONDONTWRITEBYTECODE=1'], 7)
    reg.by_service['LivestackCompilationVerifier']['Environment'] = (['PYTHONPATH=' + a_np, 'PYTHONDONTWRITEBYTECODE=1'], 7)
    config_file.write_text(json.dumps(w['original_cfg'], indent=2))
    sim.labels = {'release': real_bundles['A']['name']}
    sim.state = 'RUNNING'
    sim.fail_on_b = True
    sim.b_node_py = str(tmp_path / 'win-releases' / cfg_c['name'] / 'node-py')
    sim.order.clear()

    rc = w['make_u'](cfg_c).once()
    assert rc['outcome'] == 'rolled_back', rc
    assert json.loads(config_file.read_text()) == w['original_cfg'], 'worker config JSON not restored on rollback'
    assert 'PYTHONPATH=' + a_np in reg.values['Environment'][0]
    v_env_after = reg.by_service['LivestackCompilationVerifier']['Environment'][0]
    assert 'PYTHONPATH=' + a_np in v_env_after and 'PYTHONDONTWRITEBYTECODE=1' in v_env_after
    assert sim.state == 'RUNNING' and sim.labels['release'] == real_bundles['A']['name']
    assert sim.order == expected_seq + expected_seq
    assert w['verifier_cfg_file'].read_bytes() == w['verifier_cfg_bytes']


def test_windows_verifier_only_failure_rolls_back_both_services_in_order(tmp_path, real_bundles, signer):
    w = _setup_win_world(tmp_path, real_bundles, signer)
    reg, sim = w['reg'], w['sim']
    a_np = w['a_np']
    # Verifier starts RUNNING on B (passes start poll), then stops being RUNNING before local_healthy checks it.
    b_np = str(tmp_path / 'win-releases' / real_bundles['B']['name'] / 'node-py')
    sim.crash_verifier_on_nodepy = b_np
    sim.crash_verifier_on_poll = True

    result = w['make_u'](real_bundles['B']).once()
    assert result['outcome'] == 'rolled_back', result
    assert 'PYTHONPATH=' + a_np in reg.values['Environment'][0]
    assert 'PYTHONPATH=' + a_np in reg.by_service['LivestackCompilationVerifier']['Environment'][0]
    assert sim.services['LivestackWorkloadWorker']['state'] == 'RUNNING'
    assert sim.services['LivestackCompilationVerifier']['state'] == 'RUNNING'
    expected_seq = [('stop', 'LivestackWorkloadWorker'), ('stop', 'LivestackCompilationVerifier'),
                    ('start', 'LivestackCompilationVerifier'), ('start', 'LivestackWorkloadWorker')]
    assert sim.order == expected_seq + expected_seq
    assert w['verifier_cfg_file'].read_bytes() == w['verifier_cfg_bytes']


def test_windows_verifier_start_failure_aborts_before_worker_start_and_rolls_back(tmp_path, real_bundles, signer):
    w = _setup_win_world(tmp_path, real_bundles, signer)
    a_np = w['a_np']
    sim, reg = w['sim'], w['reg']
    # Fail verifier start only on target B by failing first restart's verifier start, then succeeding on rollback:
    # easiest deterministic toggle: fail_verifier_start once via stateful hook in runner.
    orig_runner = sim.runner
    verifier_failed_once = [False]

    def flaky_start_once(argv, timeout=60, env=None, cwd=None):
        if argv[:2] == ['sc.exe', 'start'] and argv[2] == 'LivestackCompilationVerifier' and not verifier_failed_once[0]:
            verifier_failed_once[0] = True
            # Delegate to sim to record the start, but force service query to never see RUNNING for this round:
            orig_runner(argv, timeout=timeout, env=env, cwd=cwd)
            sim.services['LivestackCompilationVerifier']['state'] = 'START_PENDING'
            return 1, '', 'simulated verifier start failure on new release'
        return orig_runner(argv, timeout=timeout, env=env, cwd=cwd)

    w['backend'].runner = flaky_start_once
    u = w['make_u'](real_bundles['B'])
    u.runner = flaky_start_once
    u.backend.sleep = lambda s: None
    result = u.once()
    assert result['outcome'] == 'rolled_back', result
    # Both services restored to A and RUNNING; forward sequence never started worker after verifier failed.
    order = sim.order
    # Expected forward: stop w, stop v, start v (fails); rollback: stop w, stop v, start v, start w
    assert order[:3] == [('stop', 'LivestackWorkloadWorker'), ('stop', 'LivestackCompilationVerifier'),
                         ('start', 'LivestackCompilationVerifier')]
    assert order[3:] == [('stop', 'LivestackWorkloadWorker'), ('stop', 'LivestackCompilationVerifier'),
                         ('start', 'LivestackCompilationVerifier'), ('start', 'LivestackWorkloadWorker')]
    assert 'PYTHONPATH=' + a_np in reg.values['Environment'][0]
    assert 'PYTHONPATH=' + a_np in reg.by_service['LivestackCompilationVerifier']['Environment'][0]
    assert sim.services['LivestackCompilationVerifier']['state'] == 'RUNNING'


def test_windows_verifier_absent_or_disabled_is_not_touched(tmp_path, real_bundles, signer):
    # Case 1: verifier configured (default name) but NOT installed -> worker-only switch, no verifier sc/registry calls.
    w = _setup_win_world(tmp_path, real_bundles, signer, verifier_installed=False)
    r = w['make_u'](real_bundles['B']).once()
    assert r['outcome'] == 'updated', r
    assert all('LivestackCompilationVerifier' not in entry for entry in w['sim'].order), w['sim'].order
    assert all(s != 'LivestackCompilationVerifier' for s, *_ in w['reg'].set_calls)
    b_np = str(tmp_path / 'win-releases' / real_bundles['B']['name'] / 'node-py')
    assert 'PYTHONPATH=' + b_np in w['reg'].values['Environment'][0]

    # Case 2: verifier installed but `verifier_service_name` explicitly null or "" -> co-switch disabled.
    for disabled in (None, ''):
        w2 = _setup_win_world(tmp_path / ('dis-' + ('none' if disabled is None else 'empty')),
                              real_bundles, signer, verifier_installed=True,
                              extra_su={'verifier_service_name': disabled})
        r2 = w2['make_u'](real_bundles['B']).once()
        assert r2['outcome'] == 'updated', r2
        v_env = w2['reg'].by_service['LivestackCompilationVerifier']['Environment'][0]
        assert 'PYTHONPATH=' + w2['a_np'] in v_env, 'disabled verifier env was modified'
        assert all(s != 'LivestackCompilationVerifier' for _, s in w2['sim'].order)


def test_windows_default_releases_dir_staging_parent_and_config_validation(tmp_path, real_bundles, signer):
    # releases_dir omitted: default derived from current PYTHONPATH parent (C:\yakgrid\releases equivalent).
    w = _setup_win_world(tmp_path, real_bundles, signer, extra_su={'releases_dir': None})
    del w['cfg']['self_update']['releases_dir']
    w['backend']._active_verifier = None

    smoke_cwds = []
    orig_runner = w['sim'].runner

    def recording_runner(argv, timeout=60, env=None, cwd=None):
        if cwd is not None and '-c' in argv[:4]:
            smoke_cwds.append(Path(cwd))
        return orig_runner(argv, timeout=timeout, env=env, cwd=cwd)

    u = su.SelfUpdater(w['cfg'], w['config_file'], backend=w['backend'],
                       client=w['make_u'](real_bundles['B']).client, runner=recording_runner,
                       clock=lambda: w['cb'][0], sleep=lambda s: w['cb'].__setitem__(0, w['cb'][0] + s),
                       download=lambda url, dest, m: Path(dest).write_bytes(real_bundles['B']['tar']),
                       platform_name='windows')
    expected_releases = Path(w['a_np']).parent.parent.resolve()
    assert u.releases_dir == expected_releases
    result = u.once()
    assert result['outcome'] == 'updated', result
    assert len(smoke_cwds) == 1
    staging_cwd = smoke_cwds[0]
    assert staging_cwd.parent == expected_releases and staging_cwd.name.startswith('.stage-livestack-')
    # Staging is NEVER inside worker state_dir (which on Windows is locked to SYSTEM/Admins + service account only)
    # and always directly under the releases store parent so the service account inherits RX ACLs.
    assert Path(w['cfg']['state_dir']) not in staging_cwd.parents and staging_cwd.parent != Path(w['cfg']['state_dir'])

    # Invalid verifier_service_name type fails config validation up front.
    with pytest.raises(su.SelfUpdateError, match='verifier_service_name'):
        su.SelfUpdater(dict(w['cfg'], self_update={'verifier_service_name': 123}), w['config_file'],
                       backend=w['backend'], platform_name='windows', client=w['make_u'](real_bundles['B']).client)


def test_windows_config_bytes_backslash_paths_and_replace_node_py():
    old_np = r'C:\yakgrid\releases\livestack-11111111\node-py'
    new_np = r'C:\yakgrid\releases\livestack-22222222\node-py'
    body = dict(handlers={'yakgrid.probe.v1': {'argv': ['python.exe', old_np + r'\livestack_node\workloads\probe.py']}},
                labels={'release': 'livestack-11111111', 'os': 'windows'})
    out = osp.WindowsScmBackend._update_config_bytes(json.dumps(body).encode(), old_np, new_np,
                                                     'livestack-22222222')
    parsed = json.loads(out)
    assert parsed['handlers']['yakgrid.probe.v1']['argv'][1] == new_np + r'\livestack_node\workloads\probe.py'
    assert parsed['labels']['release'] == 'livestack-22222222' and parsed['labels']['os'] == 'windows'

    assert osp.replace_node_py('/a/node-py:/deps', '/b/node-py', ':') == '/b/node-py:/deps'
    assert osp.replace_node_py('', '/b/node-py', ':') == '/b/node-py'
    assert osp.replace_node_py(r'C:\r\a\node-py;D:\deps', r'C:\r\b\node-py', ';') == r'C:\r\b\node-py;D:\deps'
    with pytest.raises(osp.PlatformError):
        osp.replace_node_py('/a/node-py:/b/node-py', '/c/node-py', ':')


# ---- state bounds, AST Python 3.9, stdlib-only import ----------------------------------------------

def test_corrupt_state_fails_closed_and_state_file_stays_under_64kib(tmp_path, real_bundles, signer):
    world = LinuxWorld(tmp_path, real_bundles, signer['pub'])
    state_path = world.state_dir / 'self-update-state.json'
    state_path.write_text('{corrupt json')
    u = make_updater(world, FakeClient(None, signer['pub']), {})
    with pytest.raises(su.SelfUpdateError, match='state_file_unreadable'):
        u.once()
    assert state_path.read_text() == '{corrupt json' and world.restart_count == 0

    big = dict(history=[dict(at=i, blob='x' * 400) for i in range(200)],
               rejected={'%040x' % i: 1000.0 + i for i in range(500)}, last_outcome='test')
    u.state.save(big)
    raw = state_path.read_text()
    assert len(raw.encode()) <= su.MAX_STATE_BYTES
    loaded = u.state.load()
    assert len(loaded['history']) <= su.MAX_HISTORY and len(loaded['rejected']) <= su.MAX_REJECTED


def test_python39_ast_grammar_for_all_new_and_changed_modules():
    files = [
        NODE_PY / 'livestack_node' / 'workloads' / name
        for name in ('self_update.py', 'self_update_platform.py', 'worker_releases.py',
                     'worker_release_routes.py', 'ed25519_pure.py', 'unit_autobuild.py', 'worker.py')
    ]
    files.append(NODE_PY / 'scripts' / 'publish-worker-release.py')
    files.append(NODE_PY / 'deploy' / 'self-update' / 'self-update-launcher.py')
    match_cls = getattr(ast, 'Match', ())
    except_star = getattr(ast, 'ExceptStar', ())
    for path in files:
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path), feature_version=(3, 9))
        bad = []
        if match_cls:
            bad += [n for n in ast.walk(tree) if isinstance(n, match_cls)]
        if except_star:
            bad += [n for n in ast.walk(tree) if isinstance(n, except_star)]
        assert not bad, f'{path}: Python 3.9-incompatible AST nodes {bad}'


def test_self_update_modules_import_without_cryptography_or_pydantic(tmp_path):
    script = """
import importlib.abc, sys
class BlockThirdParty(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        root = fullname.split('.')[0]
        if root in ('cryptography', 'pydantic', 'pydantic_core', 'nacl', 'jsonschema', 'fastapi'):
            raise ModuleNotFoundError('blocked third-party module', name=fullname)
sys.meta_path.insert(0, BlockThirdParty())
import livestack_node.workloads.self_update
import livestack_node.workloads.worker_releases
import livestack_node.workloads.self_update_platform
import livestack_node.workloads.ed25519_pure
print('clean stdlib import ok')
"""
    env = dict(os.environ, PYTHONPATH=str(NODE_PY))
    done = subprocess.run([sys.executable, '-B', '-c', script], cwd=str(tmp_path), env=env,
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert 'clean stdlib import ok' in done.stdout


# ---- real HTTP end-to-end: authority + WorkloadClient + download + switch + worker-status ------------

def test_full_http_self_update_end_to_end_and_cli_check(tmp_path, real_bundles, signer, monkeypatch, capsys):
    store = WorkloadStore(tmp_path / 'auth-state' / 'jobs.db', handlers={'a.v1'})
    server = WorkloadServer(('127.0.0.1', 0), store, [
        Principal('admin', 'a' * 32, 'admin', ('a.v1',)),
        Principal('w1', 'w' * 32, 'worker', worker='w1', host='h1'),
    ], worker_releases_max_bundles=3)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    try:
        # Publish B over real HTTP admin route from tarball file bytes.
        m_b_url = '/v1/workloads/worker-releases/publish?release=%s&commit=%s' % (
            real_bundles['B']['name'], real_bundles['B']['commit'])
        req = urllib.request.Request(base + m_b_url, data=real_bundles['B']['tar'], method='POST',
                                     headers={'Authorization': 'Bearer ' + 'a' * 32, 'Content-Type': 'application/gzip'})
        with urllib.request.urlopen(req, timeout=30) as resp:
            published = json.loads(resp.read())
        assert published['envelope']['manifest']['bundle_sha256'] == real_bundles['B']['sha']

        # Pin with the REAL authority release pubkey (from its key file on disk).
        authority_pub = server._worker_release_store.public_key_hex() if getattr(server, '_worker_release_store', None) else None
        from livestack_node.workloads.worker_releases import get_store
        authority_pub = get_store(server).public_key_hex()
        world = LinuxWorld(tmp_path / 'worker', real_bundles, authority_pub)
        # Seed initial worker registration in authority store on release A.
        def report_for(svc):
            return dict(capacity={'cpu': 2, 'memory_bytes': 100}, available={'cpu': 2, 'memory_bytes': 100},
                        labels=dict(svc['labels']), handlers=['a.v1'], ready=svc['active'] == 'active')

        store.register('w1', 'h1', 'boot-initial', report_for(world.svc))

        def on_restart(w):
            # New process re-registers over store with labels derived from its new PYTHONPATH RELEASE.json.
            store.register('w1', 'h1', 'boot-after-%d' % w.svc['pid'], report_for(w.svc))

        world.on_restart = on_restart
        world.cfg['authority'] = base
        world.cfg['token'] = 'w' * 32  # REAL worker token (not admin!)
        client = WorkloadClient(base, 'w' * 32, timeout=15)
        try:
            import time as _time
            u = su.SelfUpdater(world.cfg, world.config_path, client=client, runner=world.runner,
                               clock=_time.time, sleep=_time.sleep,
                               platform_name='linux', proc_root=world.proc_root, unit_dir=world.unit_dir)
            # Both CLI calls must observe the same private service as u.once().
            # A real worker with the identical unit name may run on the host.
            # Keep release resolution, the signed HTTP check and CLI code intact.
            backend = osp.make_backend

            def private_backend(platform_name, su_cfg, cfg, **kwargs):
                assert su_cfg['unit_dir'] == str(world.unit_dir)
                kwargs.update(runner=world.runner, proc_root=world.proc_root)
                return backend('linux', su_cfg, cfg, **kwargs)

            monkeypatch.setattr(osp, 'make_backend', private_backend)
            world.config_path.write_text(json.dumps(world.cfg))

            def check_version(installed, outcome):
                rc = su.main(['--config', str(world.config_path), '--check'])
                captured = capsys.readouterr()
                assert rc == 0
                for secret in (TOKEN_SECRET, world.cfg['token']):
                    assert secret not in captured.out and secret not in captured.err
                report = json.loads(captured.out.strip())
                assert report['current_release'] == real_bundles[installed]['name']
                assert report['desired_release'] == real_bundles['B']['name']
                assert report['outcome'] == outcome

            check_version('A', 'update_available')
            assert world.restart_count == 0
            # No `download` override: real default_download_stream fetches bundle over HTTP from authority.
            result = u.once()
            assert result['outcome'] == 'updated', result
            assert result['release'] == real_bundles['B']['name']
            # Roster sees the worker on the new release label.
            from livestack_node.workloads.roster import build as build_roster
            entries = build_roster(store, server.principals)['workers']
            assert entries[0]['labels']['release'] == real_bundles['B']['name']

            # Second tick: up to date via real HTTP manifest, no extra restart.
            r2 = u.once()
            assert r2['outcome'] == 'up_to_date' and world.restart_count == 1

            check_version('B', 'up_to_date')
            assert world.restart_count == 1
        finally:
            client.close()
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


# ---- deploy templates and stable launcher ----------------------------------------------------------

def test_deploy_templates_and_install_script_render_and_launcher(tmp_path):
    deploy = NODE_PY / 'deploy' / 'self-update'
    cfg = tmp_path / 'worker.json'
    cfg.write_text(json.dumps(dict(state_dir=str(tmp_path / 'st'))))
    env = dict(os.environ, HOME=str(tmp_path / 'home'))
    for mode, ext in (('--systemd', '.service'), ('--launchd', '.plist')):
        done = subprocess.run(['bash', str(deploy / 'install-self-update.sh'), '--config', str(cfg), mode, '--dry-run'],
                              capture_output=True, text=True, env=env, timeout=20)
        assert done.returncode == 0, done.stderr
        for line in done.stdout.splitlines():
            if line.startswith('rendered systemd user units into '):
                out_dir = Path(line.split('into ', 1)[1])
                for f in out_dir.iterdir():
                    assert '@PYTHON@' not in f.read_text() and '@CONFIG@' not in f.read_text()
            if line.startswith('rendered launchd plist at '):
                plist_file = Path(line.split('at ', 1)[1])
                parsed_out = plistlib.loads(plist_file.read_bytes())
                assert parsed_out['Label'] and str(cfg) in parsed_out['ProgramArguments']
                for token in ('@PYTHON@', '@LAUNCHER@', '@CONFIG@', '@LABEL@', '@LOG_OUT@', '@LOG_ERR@'):
                    assert token not in plist_file.read_text()
    # Parse launchd plist rendered in dry-run temp dir via find in temp dirs under /tmp created by mktemp
    # Directly render via sed-like substitution into tmp plist and parse with plistlib (valid XML check):
    import re
    raw_plist = (deploy / 'io.livestack.worker-self-update.plist').read_text()
    for k, v in (('@PYTHON@', '/usr/bin/python3'), ('@LAUNCHER@', '/lib/launch.py'), ('@CONFIG@', str(cfg)),
                 ('@LABEL@', 'io.test'), ('@LOG_OUT@', '/tmp/o'), ('@LOG_ERR@', '/tmp/e')):
        raw_plist = raw_plist.replace(k, v)
    parsed = plistlib.loads(raw_plist.encode())
    assert parsed['StartInterval'] == 900 and parsed['RunAtLoad'] is False

    # Launcher finds pythonpath from a plist and from fallback newest release dir.
    spec = importlib.util.spec_from_file_location('su_launcher', deploy / 'self-update-launcher.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fake_rel = tmp_path / 'fallback-releases' / ('livestack-' + '9' * 8) / 'node-py'
    (fake_rel / 'livestack_node' / 'workloads').mkdir(parents=True)
    (fake_rel / 'livestack_node' / 'workloads' / 'self_update.py').write_text('')
    assert mod._newest_self_update_node_py(tmp_path / 'fallback-releases') == str(fake_rel)
    assert mod.main(['--bad-args']) == 2


def test_linux_exclusive_device_fence_defers_and_never_switches(tmp_path, real_bundles, signer, monkeypatch):
    from livestack_node.workloads import host_release
    world = LinuxWorld(tmp_path, real_bundles, signer['pub'])
    m_b = signer['manifest_for'](real_bundles['B'])
    client = FakeClient(signer['envelope'](m_b), signer['pub'], world.status)
    u = make_updater(world, client, {real_bundles['B']['sha']: real_bundles['B']['tar']})

    monkeypatch.setattr(host_release, 'device_fences',
                        lambda url=None, timeout=3: dict(state='fenced', leases=[dict(device_id='0', owner='train', state='exclusive')]))
    r = u.once()
    assert r['outcome'] == 'deferred' and r['deferred'] == 'host_fenced' and world.restart_count == 0

    monkeypatch.setattr(host_release, 'device_fences',
                        lambda url=None, timeout=3: dict(state='unknown', leases=[], reason='broker_unreachable:timeout'))
    r2 = u.once()
    assert r2['outcome'] == 'deferred' and r2['deferred'] == 'host_fence_unknown' and world.restart_count == 0

    # no_broker (non-broker host without hostd unit installed) is clear to roll.
    monkeypatch.setattr(host_release, 'device_fences',
                        lambda url=None, timeout=3: dict(state='no_broker', leases=[]))
    assert u.once()['outcome'] == 'updated'


# ---- best-effort prune of read-only release dirs & durable pending=None before prune ----------------

def _make_readonly_release_dir(releases, name, mtime):
    """Real POSIX read-only tree (dirs 0555, files 0444), like operator-built `chmod -R a-w` releases."""
    rel = Path(releases) / name
    sub = rel / 'node-py' / 'livestack_node'
    sub.mkdir(parents=True)
    f = sub / '__init__.py'
    f.write_text('# readonly\n')
    os.chmod(str(f), 0o444)
    os.chmod(str(sub), 0o555)
    os.chmod(str(rel / 'node-py'), 0o555)
    os.chmod(str(rel), 0o555)
    os.utime(str(rel), (mtime, mtime))
    return rel


def _restore_modes(path):
    p = Path(path)
    if not p.exists():
        return
    for dirpath, dirnames, filenames in os.walk(p):
        os.chmod(dirpath, 0o755)
        for name in filenames:
            os.chmod(Path(dirpath) / name, 0o644)
    os.chmod(p, 0o755)


def test_prune_releases_removes_real_readonly_0555_dirs_and_only_returns_pruned(tmp_path):
    releases = tmp_path / 'releases'
    releases.mkdir()
    active = releases / ('livestack-' + '2' * 8)
    prev = releases / ('livestack-' + '1' * 8)
    for d in (active, prev):
        (d / 'node-py').mkdir(parents=True)
    os.utime(str(active), (5000, 5000))
    os.utime(str(prev), (4000, 4000))
    stale1 = _make_readonly_release_dir(releases, 'livestack-0000000a', 1000)
    keep_extra = _make_readonly_release_dir(releases, 'livestack-0000000b', 3000)
    try:
        u = su.SelfUpdater.__new__(su.SelfUpdater)
        u.releases_dir = releases
        u.clock = __import__('time').time

        class _B:
            def current_node_py(self):
                return active / 'node-py'
        u.backend = _B()
        pruned = u._prune_releases(active, prev)
        assert pruned == [stale1.name], pruned
        assert not stale1.exists()
        assert active.exists() and prev.exists() and keep_extra.exists()
    finally:
        _restore_modes(stale1)
        _restore_modes(keep_extra)


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='reads /proc')
def test_prune_releases_keeps_a_release_another_running_process_imports_from(tmp_path):
    releases = tmp_path / 'releases'
    names = ['livestack-' + c * 8 for c in '12345']   # oldest first; 5 is active, 4 previous
    for age, name in enumerate(names):
        (releases / name / 'node-py').mkdir(parents=True)
        os.utime(releases / name, (1000 + age, 1000 + age))
    other = subprocess.Popen([sys.executable, '-c', 'print("up", flush=True); input()'], text=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             env=dict(os.environ, PYTHONPATH=f'{releases / names[0] / "node-py"}:/elsewhere'))
    try:
        assert other.stdout.readline() == 'up\n'
        u = su.SelfUpdater.__new__(su.SelfUpdater)
        u.releases_dir, u.clock = releases, __import__('time').time

        class _B:
            def current_node_py(self):
                return releases / names[4] / 'node-py'
        u.backend = _B()
        u._prune_releases(releases / names[4], releases / names[3])
        assert (releases / names[0]).is_dir()
        assert not (releases / names[1]).exists()
    finally:
        other.communicate('\n', timeout=10)


def test_finish_pending_persists_pending_none_before_prune_and_survives_stubborn_rmtree(tmp_path, signer, monkeypatch):
    state_dir = tmp_path / 'state'
    state_dir.mkdir()
    releases = tmp_path / 'releases'
    b_name, a_name = 'livestack-' + '2' * 8, 'livestack-' + '1' * 8
    for name in (b_name, a_name):
        (releases / name / 'node-py').mkdir(parents=True)
    b_commit, a_commit = '2' * 40, '1' * 40
    for name, commit in ((b_name, b_commit), (a_name, a_commit)):
        (releases / name / 'node-py' / 'RELEASE.json').write_text(
            json.dumps(dict(commit=commit, content_hash='c' * 64)))

    m_b = dict(version=1, release=b_name, commit=b_commit, content_hash='c' * 64, bundle_sha256='b' * 64,
               bundle_size=1234, bundle_url=wr.BUNDLE_ROUTE_PREFIX + 'b' * 64, published_at=1000)
    env = signer['envelope'](m_b)
    cfg = dict(authority='http://127.0.0.1:1', token=TOKEN_SECRET, state_dir=str(state_dir),
               self_update=dict(enabled=True, update_pubkey=signer['pub'], releases_dir=str(releases)))
    config_path = state_dir / 'worker.json'
    config_path.write_text(json.dumps(cfg))

    class _Backend:
        def current_node_py(self):
            return releases / b_name / 'node-py'

        def reconciler_managed(self):
            return False

        def host_fence_blocker(self):
            return None

        def local_healthy(self, node_py, old_pid=None):
            return True

    u = su.SelfUpdater(cfg, config_path, backend=_Backend(),
                       client=FakeClient(env, signer['pub'], lambda: dict(
                           worker='w1', registered=True, ready=True, connected=True, running=0, labels={'release': b_name}, last_seen_age_s=1.0)),
                       download=lambda *a: None, platform_name='linux')
    pending = dict(release=b_name, commit=b_commit, node_py=str(releases / b_name / 'node-py'),
                   previous_release=a_name, previous_node_py=str(releases / a_name / 'node-py'),
                   bundle_sha256='b' * 64, receipt={'kind': 'test'})
    u.state.save(dict(pending=pending, history=[], rejected={}, current_release=b_name))

    # Make EVERY rmtree raise OSError even on retry: cleanup must still be best-effort and non-fatal.
    def stubborn_rmtree(*args, **kwargs):
        raise OSError('simulated stubborn rmtree failure')
    monkeypatch.setattr(su.shutil, 'rmtree', stubborn_rmtree)

    observed_pending_at_prune = []
    real_prune = u._prune_releases

    def spy_prune(*args, **kwargs):
        on_disk = json.loads((state_dir / 'self-update-state.json').read_text())
        observed_pending_at_prune.append(on_disk['pending'])
        return real_prune(*args, **kwargs)
    u._prune_releases = spy_prune

    poll_calls = []
    u._poll_health = lambda *a, **kw: poll_calls.append(1) or True

    result = u.once()
    assert result['outcome'] == 'updated' and result['recovered_pending'] is True
    assert observed_pending_at_prune == [None], 'pending=None was not saved to disk before prune ran'
    assert len(poll_calls) == 1
    assert json.loads((state_dir / 'self-update-state.json').read_text())['pending'] is None

    # Next tick must NOT re-run _finish_pending; worker is up to date -> outcome up_to_date.
    result2 = u.once()
    assert result2['outcome'] == 'up_to_date'
    assert len(poll_calls) == 1, '_finish_pending re-ran after a completed update'


def test_normal_success_saves_pending_none_before_prune_and_survives_rmtree_errors(tmp_path, real_bundles, signer, monkeypatch):
    world = LinuxWorld(tmp_path, real_bundles, signer['pub'])
    m_b = signer['manifest_for'](real_bundles['B'])
    client = FakeClient(signer['envelope'](m_b), signer['pub'], world.status)
    u = make_updater(world, client, {real_bundles['B']['sha']: real_bundles['B']['tar']})

    def boom_rmtree(*args, **kwargs):
        raise OSError('simulated rmtree always failing')
    monkeypatch.setattr(su.shutil, 'rmtree', boom_rmtree)

    seen_at_prune = []
    real_prune = u._prune_releases

    def spy_prune(*args, **kwargs):
        state_file = Path(u.state_dir) / 'self-update-state.json'
        seen_at_prune.append(json.loads(state_file.read_text())['pending'])
        return real_prune(*args, **kwargs)
    u._prune_releases = spy_prune

    result = u.once()
    assert result['outcome'] == 'updated', result
    assert seen_at_prune == [None]
    assert u.once()['outcome'] == 'up_to_date'


def test_main_logs_full_traceback_to_stderr_and_compact_bounded_json(monkeypatch, tmp_path, capsys):
    cfg_path = tmp_path / 'w.json'
    cfg_path.write_text(json.dumps(dict(authority='http://127.0.0.1:1', token='t' * 40,
                                        state_dir=str(tmp_path / 's'), self_update={'enabled': True})))

    class BoomUpdater:
        def __init__(self, *a, **kw):
            pass

        def once(self, force=False):
            raise RuntimeError('boom-' + 'z' * 600)

    monkeypatch.setattr(su, 'SelfUpdater', BoomUpdater)
    rc = su.main(['--config', str(cfg_path), '--once'])
    cap = capsys.readouterr()
    assert rc == 1
    assert 'Traceback (most recent call last):' in cap.err
    assert 'RuntimeError:' in cap.err
    assert 'z' * 201 not in cap.err, 'traceback lines not truncated to <=200 chars'
    lines = cap.out.strip().splitlines()
    assert len(lines) == 1 and 'Traceback' not in cap.out and 't' * 40 not in cap.out and 't' * 40 not in cap.err
    parsed = json.loads(lines[0])
    assert parsed['outcome'] == 'failed' and len(parsed['reason']) <= 220

    # Outer constructor failure also logs traceback and returns 2.
    def bad_ctor(*a, **kw):
        raise RuntimeError('ctor-boom')
    monkeypatch.setattr(su, 'SelfUpdater', bad_ctor)
    rc2 = su.main(['--config', str(cfg_path), '--once'])
    cap2 = capsys.readouterr()
    assert rc2 == 2 and 'Traceback (most recent call last):' in cap2.err and json.loads(cap2.out)['outcome'] == 'failed'
