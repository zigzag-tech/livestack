"""Authority-side signed worker release manifests and bounded bundle store (stdlib at import time).

Release bundle: a deterministic tar.gz whose members are all regular files (plus directories) under
`node-py/` — the exact release layout of `scripts/build-worker-release.py`. The Ed25519 signature
covers `canonical_manifest_bytes(manifest)`; workers verify with `ed25519_pure.verify` against a
pinned key, so neither signing key material nor `cryptography` ever needs to be on a worker.

Bounds (enforced here, documented in docs/worker-self-update.md):
  MAX_STORED_BUNDLES = 3   release tarballs retained in `worker-releases/bundles/` (active never pruned)
  MAX_BUNDLES_LIMIT = 10   ceiling on an operator-configured retention count (never unbounded)
  MAX_BUNDLE_BYTES = 128 MiB per tarball; MAX_EXTRACTED_BYTES = 1 GiB uncompressed; MAX_BUNDLE_FILES = 50,000
  KEY_FILE = `authority-release-ed25519.pem` under the authority state dir, mode 0600 (never logged).

Publisher CLI (local state dir or remote admin HTTP):
  python -m livestack_node.workloads.worker_releases publish --release-dir DIR --state-dir AUTHORITY_STATE_DIR
  python -m livestack_node.workloads.worker_releases publish --release-dir DIR --authority URL [--token-file F]
  python -m livestack_node.workloads.worker_releases pubkey --state-dir AUTHORITY_STATE_DIR
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import tarfile
import tempfile
import threading
import time
from urllib.parse import urlencode

from .model import WorkloadError
from .host_release import content_hash as tree_content_hash

try:  # authority hosts are POSIX; guard keeps importable on Windows for tooling/tests
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

ALG = 'ed25519'
MAX_STORED_BUNDLES = 3
MAX_BUNDLES_LIMIT = 10
MAX_BUNDLE_BYTES = 128 * 1024 * 1024
MAX_EXTRACTED_BYTES = 1024 * 1024 * 1024
MAX_BUNDLE_FILES = 50000
MAX_MANIFEST_BYTES = 8192
MAX_RELEASE_JSON_BYTES = 65536
BUNDLE_ROUTE_PREFIX = 'worker-releases/bundles/'
KEY_FILENAME = 'authority-release-ed25519.pem'
RELEASE_NAME_RE = re.compile(r'^livestack-[0-9a-f]{8}(?:\+[A-Za-z0-9._-]{1,40})?$')
COMMIT_RE = re.compile(r'^[0-9a-f]{40}$')
SHA256_RE = re.compile(r'^[0-9a-f]{64}$')
MANIFEST_KEYS = {'version', 'release', 'commit', 'content_hash', 'bundle_sha256', 'bundle_size',
                 'bundle_url', 'published_at', 'min_version'}


def canonical_manifest_bytes(manifest):
    raw = json.dumps(manifest, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False).encode('utf-8')
    if len(raw) > MAX_MANIFEST_BYTES:
        raise WorkloadError('worker release manifest exceeds byte bound', 400)
    return raw


def validate_manifest(manifest):
    if not isinstance(manifest, dict) or set(manifest) - MANIFEST_KEYS:
        raise WorkloadError('invalid worker release manifest fields', 400)
    if manifest.get('version') != 1 or type(manifest.get('version')) is not int:
        raise WorkloadError('unsupported worker release manifest version', 400)
    release = manifest.get('release')
    if not isinstance(release, str) or not RELEASE_NAME_RE.fullmatch(release) or '..' in release:
        raise WorkloadError('invalid worker release name', 400)
    for key in ('commit',):
        if not isinstance(manifest.get(key), str) or not COMMIT_RE.fullmatch(manifest[key]):
            raise WorkloadError('invalid worker release commit', 400)
    for key in ('bundle_sha256', 'content_hash'):
        if not isinstance(manifest.get(key), str) or not SHA256_RE.fullmatch(manifest[key]):
            raise WorkloadError('invalid worker release ' + key, 400)
    size = manifest.get('bundle_size')
    if type(size) is not int or not 1 <= size <= MAX_BUNDLE_BYTES:
        raise WorkloadError('invalid worker release bundle_size', 400)
    if manifest.get('bundle_url') != BUNDLE_ROUTE_PREFIX + manifest['bundle_sha256']:
        raise WorkloadError('worker release bundle_url must be its content-addressed route', 400)
    if 'min_version' in manifest and (type(manifest['min_version']) is not int or manifest['min_version'] < 1):
        raise WorkloadError('invalid worker release min_version', 400)
    canonical_manifest_bytes(manifest)
    return manifest


def safe_member_relpath(name):
    """Validated POSIX path inside the bundle. Only `node-py/...` paths, no `..`, backslashes, drives or leading `/`."""
    if not isinstance(name, str) or not name or '\x00' in name or '\\' in name or name.startswith('/'):
        raise WorkloadError('unsafe path in worker release bundle', 400)
    if re.match(r'^[A-Za-z]:', name):
        raise WorkloadError('unsafe drive path in worker release bundle', 400)
    rel = name
    while rel.startswith('./'):
        rel = rel[2:]
    raw_parts = rel.split('/')
    parts = [p for p in raw_parts if p != '']
    if not parts or any(p in ('.', '..') for p in parts) or parts[0] != 'node-py' or len(parts) < 2:
        raise WorkloadError('bundle member outside node-py/ or traversal', 400)
    clean = '/'.join(parts)
    return clean, parts[1:]


def _hash_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def content_hash_for_digests(digests):
    h = hashlib.sha256()
    for rel in sorted(digests):
        h.update(('%s\0%s\n' % (rel, digests[rel])).encode('utf-8'))
    return h.hexdigest()


def _content_rel(parts_under_node_py):
    """Parts after `node-py/` if this file belongs in content_hash, else None."""
    if not parts_under_node_py:
        return None
    rel = '/'.join(parts_under_node_py)
    if rel == 'RELEASE.json' or parts_under_node_py[-1] == 'RELEASE.json':
        return None
    if '__pycache__' in parts_under_node_py or rel.endswith('.pyc'):
        return None
    return rel


def inspect_tarball(tar_path, expected_commit=None):
    """Validate a bundle tarball and return {commit, content_hash, files} (never extracts to disk)."""
    digests = {}
    release_meta = None
    members = 0
    total_bytes = 0
    with tarfile.open(str(tar_path), 'r:*') as tar:
        while True:
            member = tar.next()
            if member is None:
                break
            rel, under = safe_member_relpath(member.name)
            members += 1
            if members > MAX_BUNDLE_FILES:
                raise WorkloadError('worker release bundle has too many members', 400)
            if member.isdir():
                continue
            if not member.isfile():
                raise WorkloadError('bundle member must be a regular file or directory', 400)
            if member.size < 0 or member.size > MAX_EXTRACTED_BYTES:
                raise WorkloadError('bundle member size out of bounds', 400)
            total_bytes += member.size
            if total_bytes > MAX_EXTRACTED_BYTES:
                raise WorkloadError('worker release bundle expands past byte bound', 400)
            src = tar.extractfile(member)
            if src is None:
                raise WorkloadError('bundle member unreadable', 400)
            h = hashlib.sha256()
            read = 0
            chunks = []
            is_meta = under == ['RELEASE.json']
            while True:
                chunk = src.read(1 << 20)
                if not chunk:
                    break
                read += len(chunk)
                if read > member.size or (is_meta and read > MAX_RELEASE_JSON_BYTES):
                    raise WorkloadError('bundle member longer than declared size', 400)
                h.update(chunk)
                if is_meta:
                    chunks.append(chunk)
            if read != member.size:
                raise WorkloadError('bundle member shorter than declared size', 400)
            if is_meta:
                try:
                    release_meta = json.loads(b''.join(chunks).decode('utf-8'))
                except (ValueError, UnicodeError):
                    raise WorkloadError('bundle RELEASE.json is not valid JSON', 400)
            crel = _content_rel(under)
            if crel is not None:
                if crel in digests:
                    raise WorkloadError('duplicate bundle member path', 400)
                digests[crel] = h.hexdigest()
    if release_meta is None or not isinstance(release_meta, dict):
        raise WorkloadError('bundle lacks node-py/RELEASE.json', 400)
    commit = release_meta.get('commit')
    if not isinstance(commit, str) or not COMMIT_RE.fullmatch(commit):
        raise WorkloadError('bundle RELEASE.json has invalid commit', 400)
    if expected_commit is not None and commit != expected_commit:
        raise WorkloadError('bundle commit does not match requested release commit', 400)
    content_hash = content_hash_for_digests(digests)
    if release_meta.get('content_hash') != content_hash:
        raise WorkloadError('bundle content_hash does not match its RELEASE.json', 400)
    if 'livestack_node/workloads/worker.py' not in digests or 'livestack_node/workloads/input_cache.py' not in digests:
        raise WorkloadError('bundle is missing worker entry modules', 400)
    return dict(commit=commit, content_hash=content_hash, files=len(digests))


def extract_release_tarball(tar_path, dest_dir, expected_commit=None, expected_content_hash=None):
    """Safe extraction without `tarfile.filter` (works on stock macOS Python 3.9.6).

    Only regular files and directories directly under `node-py/` are written; links, devices and
    absolute/.. paths were refused by `inspect_tarball` and are refused again here before each write.
    After extraction the on-disk content hash and RELEASE.json commit are re-verified.
    """
    root = Path(dest_dir).resolve()
    info = inspect_tarball(tar_path, expected_commit=expected_commit)
    if expected_content_hash is not None and info['content_hash'] != expected_content_hash:
        raise WorkloadError('bundle content hash does not match signed manifest', 400)
    root.mkdir(parents=True, exist_ok=True)
    total_bytes = 0
    with tarfile.open(str(tar_path), 'r:*') as tar:
        while True:
            member = tar.next()
            if member is None:
                break
            rel, _under = safe_member_relpath(member.name)
            target = (root / Path(*rel.split('/'))).resolve()
            if target == root or os.path.commonpath([str(target), str(root)]) != str(root):
                raise WorkloadError('bundle member escapes staging directory', 400)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                raise WorkloadError('refusing non-regular bundle member during extract', 400)
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tar.extractfile(member)
            total_bytes += member.size
            if total_bytes > MAX_EXTRACTED_BYTES:
                raise WorkloadError('extracted release exceeds byte bound', 400)
            written = 0
            with open(target, 'wb') as out:
                for chunk in iter(lambda: src.read(1 << 20), b''):
                    written += len(chunk)
                    if written > member.size:
                        raise WorkloadError('bundle member overran declared size', 400)
                    out.write(chunk)
            if written != member.size:
                raise WorkloadError('bundle member truncated on extract', 400)
            os.chmod(str(target), 0o755 if (member.mode & 0o111) else 0o644)
    meta = json.loads((root / 'node-py' / 'RELEASE.json').read_text(encoding='utf-8'))
    on_disk = tree_content_hash(str(root))
    if meta.get('commit') != info['commit'] or on_disk != info['content_hash']:
        raise WorkloadError('extracted release failed post-extract hash/commit verification', 400)
    return dict(commit=info['commit'], content_hash=on_disk)


def build_bundle_tarball(release_dir, out_fileobj):
    """Write a byte-for-byte deterministic tar.gz of release_dir into binary file object.

    Fixed mtime/uid/gid/mode and sorted entries make two builds of the same tree byte-identical.
    """
    release_dir = Path(release_dir)
    base = release_dir / 'node-py'
    if not (base / 'livestack_node').is_dir() or not (base / 'RELEASE.json').is_file():
        raise WorkloadError('release dir lacks node-py/livestack_node or RELEASE.json', 400)
    paths = []
    for path in sorted(base.rglob('*')):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(base).as_posix()
        if '__pycache__' in rel.split('/') or rel.endswith('.pyc'):
            continue
        paths.append((rel, path))
    gz = gzip.GzipFile(filename='', mode='wb', fileobj=out_fileobj, mtime=0)
    try:
        with tarfile.open(fileobj=gz, mode='w', format=tarfile.GNU_FORMAT) as tar:
            for rel, path in paths:
                info = tarfile.TarInfo('node-py/' + rel)
                info.size = path.stat().st_size
                info.mtime = 0
                info.uid = info.gid = 0
                info.uname = info.gname = ''
                info.mode = 0o644
                with open(path, 'rb') as handle:
                    tar.addfile(info, handle)
    finally:
        gz.close()


class ReleaseStore:
    """Bounded signed release store rooted at `<authority_state_dir>/worker-releases`."""

    def __init__(self, state_dir, max_bundles=MAX_STORED_BUNDLES, clock=time.time):
        if type(max_bundles) is not int or not 1 <= max_bundles <= MAX_BUNDLES_LIMIT:
            raise ValueError('worker release bundle retention must be an integer from 1 to %d' % MAX_BUNDLES_LIMIT)
        self.root = Path(state_dir).resolve()
        self.dir = self.root / 'worker-releases'
        self.bundles_dir = self.dir / 'bundles'
        self.manifest_path = self.dir / 'current.json'
        self.key_path = self.root / KEY_FILENAME
        self.max_bundles = max_bundles
        self.clock = clock
        self._lock = threading.RLock()
        self._private = None
        self.dir.mkdir(parents=True, exist_ok=True)
        self.bundles_dir.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _file_lock(self):
        lock_path = self.dir / 'publish.lock'
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _load_or_create_key(self):
        with self._lock:
            if self._private is not None:
                return self._private
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
            if self.key_path.exists():
                key = serialization.load_pem_private_key(self.key_path.read_bytes(), password=None)
                if not isinstance(key, Ed25519PrivateKey):
                    raise WorkloadError('authority release signing key is not an Ed25519 key', 500)
                if os.name != 'nt':
                    os.chmod(str(self.key_path), 0o600)
            else:
                key = Ed25519PrivateKey.generate()
                pem = key.private_bytes(serialization.Encoding.PEM,
                                        serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption())
                tmp = self.key_path.with_name(KEY_FILENAME + '.tmp-%d' % os.getpid())
                fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                try:
                    with os.fdopen(fd, 'wb') as handle:
                        handle.write(pem)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(str(tmp), str(self.key_path))
                finally:
                    if tmp.exists():
                        tmp.unlink()
                if os.name != 'nt':
                    os.chmod(str(self.key_path), 0o600)
            self._private = key
            return key

    def public_key_hex(self):
        from cryptography.hazmat.primitives import serialization
        raw = self._load_or_create_key().public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        return raw.hex()

    def _sign_hex(self, message):
        return self._load_or_create_key().sign(message).hex()

    def status(self):
        """Current signed envelope, or None when no release has been published yet."""
        with self._lock:
            try:
                if self.manifest_path.stat().st_size > 4 * MAX_MANIFEST_BYTES:
                    raise WorkloadError('worker release manifest file exceeds bound', 503)
                envelope = json.loads(self.manifest_path.read_text(encoding='utf-8'))
            except FileNotFoundError:
                return None
            except ValueError:
                raise WorkloadError('worker release manifest file is unreadable', 503)
            if (not isinstance(envelope, dict) or not isinstance(envelope.get('manifest'), dict) or
                    not isinstance(envelope.get('signature'), str)):
                raise WorkloadError('worker release manifest file has invalid shape', 503)
            return envelope

    def bundle_file(self, sha256):
        if not isinstance(sha256, str) or not SHA256_RE.fullmatch(sha256):
            raise WorkloadError('invalid bundle digest', 400)
        return self.bundles_dir / (sha256 + '.tar.gz')

    def publish_release_dir(self, release_dir, name=None):
        release_dir = Path(release_dir).resolve()
        release_name = name or release_dir.name
        if not RELEASE_NAME_RE.fullmatch(release_name) or '..' in release_name:
            raise WorkloadError('release name must be livestack-<sha8> (got unsafe directory name)', 400)
        try:
            meta = json.loads((release_dir / 'node-py' / 'RELEASE.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            raise WorkloadError('release dir has no readable node-py/RELEASE.json', 400)
        commit = meta.get('commit')
        if not isinstance(commit, str) or not COMMIT_RE.fullmatch(commit):
            raise WorkloadError('release RELEASE.json commit is invalid', 400)
        with tempfile.TemporaryDirectory(prefix='release-tar-', dir=str(self.dir)) as tmp_dir:
            tar_path = Path(tmp_dir) / 'bundle.tar.gz'
            with open(tar_path, 'wb') as out:
                build_bundle_tarball(release_dir, out)
            # Cross-check the source tree hash against the tarball member hash before signing anything.
            if meta.get('content_hash') != tree_content_hash(str(release_dir)):
                raise WorkloadError('release dir content differs from its RELEASE.json content_hash', 400)
            return self._publish_tarball(tar_path, release_name, commit)

    def publish_tarball(self, tar_path, release_name, commit):
        return self._publish_tarball(Path(tar_path), release_name, commit)

    def _publish_tarball(self, tar_path, release_name, commit):
        if not isinstance(release_name, str) or not RELEASE_NAME_RE.fullmatch(release_name) or '..' in release_name:
            raise WorkloadError('invalid release name', 400)
        if not isinstance(commit, str) or not COMMIT_RE.fullmatch(commit):
            raise WorkloadError('invalid release commit', 400)
        with self._file_lock():
            size = tar_path.stat().st_size
            if not 1 <= size <= MAX_BUNDLE_BYTES:
                raise WorkloadError('bundle tarball exceeds size bound', 413)
            info = inspect_tarball(tar_path, expected_commit=commit)
            sha256 = _hash_file(tar_path)
            bundle_path = self.bundle_file(sha256)
            tmp_bundle = self.bundles_dir / ('.store-%d-%s.tmp' % (os.getpid(), sha256[:16]))
            try:
                shutil.copyfile(str(tar_path), str(tmp_bundle))
                with open(tmp_bundle, 'rb+') as fh:
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(str(tmp_bundle), str(bundle_path))
            finally:
                if tmp_bundle.exists():
                    tmp_bundle.unlink()
            manifest = dict(version=1, release=release_name, commit=commit, content_hash=info['content_hash'],
                            bundle_sha256=sha256, bundle_size=size,
                            bundle_url=BUNDLE_ROUTE_PREFIX + sha256, published_at=round(self.clock(), 3))
            validate_manifest(manifest)
            envelope = dict(alg=ALG, manifest=manifest, signature=self._sign_hex(canonical_manifest_bytes(manifest)),
                            public_key=self.public_key_hex())
            raw = json.dumps(envelope, sort_keys=True, indent=1).encode('utf-8')
            tmp_manifest = self.manifest_path.with_name('current.json.tmp-%d' % os.getpid())
            fd = os.open(str(tmp_manifest), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
            with os.fdopen(fd, 'wb') as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(str(tmp_manifest), str(self.manifest_path))
            pruned = self._prune_locked(sha256)
            return dict(envelope=envelope, pruned=pruned)


    def prune(self):
        """Prune non-active bundles to the retention count, always keeping the active bundle."""
        with self._file_lock():
            envelope = self.status()
            active_sha = (envelope.get('manifest') or {}).get('bundle_sha256') if envelope else None
            if not active_sha:
                return []
            return self._prune_locked(active_sha)

    def _prune_locked(self, active_sha256):
        candidates = []
        for path in self.bundles_dir.iterdir():
            if path.is_symlink() or not path.is_file():
                continue
            name = path.name
            if name.endswith('.tar.gz') and SHA256_RE.fullmatch(name[:-len('.tar.gz')]):
                candidates.append(path)
        active_path = self.bundle_file(active_sha256)
        others = [p for p in candidates if p != active_path and p.name[:-len('.tar.gz')] != active_sha256]
        others.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
        keep_extra = max(0, self.max_bundles - 1)
        pruned = []
        for path in others[keep_extra:]:
            try:
                path.unlink()
                pruned.append(path.name)
            except FileNotFoundError:
                pass
        # Bound half-finished temp uploads left by a killed publisher (older than 1 h only, <=32 per run).
        cutoff = self.clock() - 3600
        removed_tmp = 0
        for folder in (self.dir, self.bundles_dir):
            for path in folder.iterdir():
                if removed_tmp >= 32:
                    break
                if not (path.name.startswith('.tmp-upload-') or path.name.startswith('.store-')) or not path.is_file():
                    continue
                try:
                    if path.stat().st_mtime < cutoff:
                        path.unlink()
                        removed_tmp += 1
                except OSError:
                    pass
        return pruned


_STORE_LOCK = threading.Lock()


def get_store(server):
    """Lazy singleton per WorkloadServer (no key generated on authorities that never serve these routes)."""
    store = getattr(server, '_worker_release_store', None)
    if store is not None:
        return store
    with _STORE_LOCK:
        store = getattr(server, '_worker_release_store', None)
        if store is None:
            max_bundles = getattr(server, 'worker_releases_max_bundles', None) or MAX_STORED_BUNDLES
            store = ReleaseStore(Path(server.store.path).resolve().parent, max_bundles=max_bundles,
                                 clock=server.store.clock)
            server._worker_release_store = store
        return store


def _cli_token(args):
    if args.token_file:
        return Path(args.token_file).read_text(encoding='utf-8').strip()
    value = os.environ.get('LIVESTACK_ADMIN_TOKEN', '').strip()
    if not value:
        raise SystemExit('an admin token is required via --token-file or LIVESTACK_ADMIN_TOKEN (never argv)')
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description='Publish or inspect signed workload worker releases.')
    sub = parser.add_subparsers(dest='cmd', required=True)
    pub = sub.add_parser('publish')
    pub.add_argument('--release-dir', required=True)
    pub.add_argument('--name')
    where = pub.add_mutually_exclusive_group(required=True)
    where.add_argument('--state-dir', help='publish directly into a local authority state dir')
    where.add_argument('--authority', help='publish over HTTP(S) to this authority URL with an admin token')
    pub.add_argument('--token-file')
    key_p = sub.add_parser('pubkey')
    key_p.add_argument('--state-dir', required=True)
    args = parser.parse_args(argv)
    if args.cmd == 'pubkey':
        print(json.dumps(dict(alg=ALG, public_key=ReleaseStore(args.state_dir).public_key_hex()), sort_keys=True))
        return 0
    store_local = args.state_dir is not None
    if store_local:
        result = ReleaseStore(args.state_dir).publish_release_dir(args.release_dir, name=args.name)
        m = result['envelope']['manifest']
        print(json.dumps(dict(release=m['release'], commit=m['commit'], bundle_sha256=m['bundle_sha256'],
                              bundle_size=m['bundle_size'], pruned=result['pruned']), sort_keys=True))
        return 0
    from .. import transport
    authority = args.authority.rstrip('/')
    if not authority.startswith(('http://', 'https://')):
        raise SystemExit('--authority must be an http(s) URL')
    release_dir = Path(args.release_dir).resolve()
    release_name = args.name or release_dir.name
    with tempfile.TemporaryDirectory(prefix='publish-worker-release-') as tmp_dir:
        tar_path = Path(tmp_dir) / 'bundle.tar.gz'
        with open(tar_path, 'wb') as out:
            build_bundle_tarball(release_dir, out)
        info = inspect_tarball(tar_path)
        query = urlencode(dict(release=release_name, commit=info['commit']))
        target, path = transport.split_target(authority + '/v1/workloads/worker-releases/publish?' + query)
        body = tar_path.read_bytes()
        try:
            status, _headers, data = transport.dial(target, 'POST', path,
                                                    headers={'Authorization': 'Bearer ' + _cli_token(args),
                                                             'Content-Type': 'application/gzip',
                                                             'Content-Length': str(len(body))},
                                                    body=bytes(body), timeout=600)
        except __import__('urllib.error', fromlist=['HTTPError']).HTTPError as exc:
            detail = ''
            try:
                detail = json.loads(exc.read(65536)).get('error', '')
            except (ValueError, AttributeError):
                detail = ''
            print(json.dumps(dict(ok=False, status=exc.code, error=detail or str(exc)), sort_keys=True))
            return 1
        answer = json.loads(data.decode('utf-8'))
        m = answer['envelope']['manifest']
        print(json.dumps(dict(release=m['release'], commit=m['commit'], bundle_sha256=m['bundle_sha256'],
                              bundle_size=m['bundle_size'], status=status), sort_keys=True))
        return 0


if __name__ == '__main__':
    raise SystemExit(main())
