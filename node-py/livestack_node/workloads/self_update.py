"""Pull-based, signature-verified self-update for Livestack workload workers (Python 3.9+, stdlib only).

    python3 -m livestack_node.workloads.self_update --config worker.json --check
    python3 -m livestack_node.workloads.self_update --config worker.json --once
    python3 -m livestack_node.workloads.self_update --config worker.json --daemon

Opt-in per worker config under `"self_update": {...}` (see docs/worker-self-update.md):
  enabled (default false), update_pubkey (64 hex) or trust_on_first_use (explicit opt-in),
  unit (Linux systemd user unit; or `systemd_unit` / LIVESTACK_WORKER_UNIT), launchd_label + plist
  (macOS), service_name (Windows SCM, default LivestackWorkloadWorker), releases_dir, unit_dir,
  override_reconciler (default false: defer if `~rollout-release.conf` exists),
  health_timeout_seconds (default 180), rollback_health_timeout_seconds (default 90),
  retry_after_seconds (default 3600), health_poll_seconds (default 2), interval_seconds (daemon loop,
  default 900), smoke_timeout_seconds (default 60), kill_file, update_pubkey_file.

Runs `--once` from its OWN updater unit/timer (never inside the worker service being restarted):
  - switch + restart happen after `state.json` records a `pending` rollback receipt, so a killed
    updater resumes or rolls back on its next tick;
  - health verification checks local service health (and authority `worker-status` when supported);
  - on failed health the previous pointer + config/plist backup are restored and restarted, recorded
    as `rolled_back` (or `rollback_failed`), and the failed commit backs off before retry.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import sys
import time
import traceback
import urllib.error

from livestack_node import transport
from .model import WorkloadError
from .host_release import content_hash as tree_content_hash
from .client import WorkloadClient
from . import ed25519_pure
from . import self_update_platform as os_backends
from .worker_releases import (
    COMMIT_RE, RELEASE_NAME_RE, canonical_manifest_bytes,
    extract_release_tarball, validate_manifest,
)

SELF_UPDATE_PROTOCOL_VERSION = 1
MAX_LOCAL_RELEASES = 3          # active + previous (rollback) + at most 1 more
MAX_PRUNE_PER_RUN = 16          # bound deletion work of one run
MAX_STATE_BYTES = 65536         # state.json hard byte bound
MAX_REJECTED = 32
MAX_HISTORY = 20
KEEP_BACKUPS = 2
OWNERLESS_LOCK_STALE_S = 1800
SMOKE_TIMEOUT_DEFAULT = 60

SMOKE_CODE = (
    'import sys, livestack_node, livestack_node.workloads.worker, livestack_node.workloads.input_cache\n'
    'root = sys.argv[1].replace(chr(92), "/").rstrip("/") + "/"\n'
    'assert livestack_node.__file__.replace(chr(92), "/").startswith(root), livestack_node.__file__\n'
)

SU_KEYS = {
    'enabled', 'update_pubkey', 'update_pubkey_file', 'trust_on_first_use', 'unit', 'launchd_label', 'plist',
    'service_name', 'releases_dir', 'unit_dir', 'override_reconciler', 'health_timeout_seconds',
    'rollback_health_timeout_seconds', 'retry_after_seconds', 'health_poll_seconds', 'interval_seconds',
    'smoke_timeout_seconds', 'download_timeout_seconds', 'http_timeout_seconds', 'kill_file',
    'lock_ownerless_stale_seconds', 'python', 'home', 'uid', 'respect_device_fences', 'verifier_service_name',
}


class SelfUpdateError(Exception):
    pass


def _rmtree_onerror(func, path, exc_info):
    """`shutil.rmtree(..., onerror=...)` callback (Python 3.9-compatible, NOT 3.12 `onexc`).

    Read-only operator release dirs (`chmod -R a-w`, e.g. dir 0555 + file 0444) fail `os.unlink` with
    EACCES until the parent directory's write bit is restored. Chmod parent + entry and retry once.
    Never raises out of onerror; logs a bounded warning naming path and error when still failing.
    """
    err = exc_info[1] if exc_info and len(exc_info) > 1 else OSError('rmtree member failed')
    retried = False
    try:
        target = Path(path)
        parent = target.parent
        if parent.is_dir() and not parent.is_symlink():
            os.chmod(str(parent), 0o755)
        if target.is_dir() and not target.is_symlink():
            os.chmod(str(target), 0o755)
        else:
            os.chmod(str(target), 0o644)
        if func in (os.unlink, os.rmdir):
            func(path)
            retried = True
    except OSError as retry_error:
        err = retry_error
    if not retried:
        logging.warning('self-update cleanup could not remove %s (%s: %s) after chmod retry',
                        str(path)[:200], getattr(func, '__name__', str(func))[:40], str(err)[:160])


def _releases_in_use(root, proc_root='/proc'):
    """Release dirs under `root` named in the PYTHONPATH of a running process (Linux; empty where there is no /proc).

    Processes of other users are unreadable and skipped; the workers sharing a release root share a user."""
    root, used = Path(root).resolve(), set()
    for environ in Path(proc_root).glob('[0-9]*/environ'):
        try:
            entries = environ.read_bytes().split(b'\0')
        except OSError:
            continue
        for entry in entries:
            if not entry.startswith(b'PYTHONPATH='):
                continue
            for part in os.fsdecode(entry[len(b'PYTHONPATH='):]).split(os.pathsep):
                path = Path(part).resolve() if part else None
                if path is not None and root in path.parents:
                    used.add(root / path.relative_to(root).parts[0])
    return used


def _rmtree_best_effort(path):
    """Remove a tree best-effort, never raising. Returns True only when the directory is gone."""
    target = Path(path)
    try:
        if target.is_symlink():
            target.unlink()
        else:
            shutil.rmtree(str(target), onerror=_rmtree_onerror)
    except Exception as exc:
        logging.warning('self-update cleanup failed for %s: %s: %s',
                        str(path)[:200], type(exc).__name__, str(exc)[:160])
        return False
    try:
        still_there = target.exists() or target.is_symlink()
    except OSError:
        still_there = True
    if still_there:
        logging.warning('self-update cleanup left stubborn directory at %s', str(path)[:200])
        return False
    return True


def _log_exception(exc, label='self-update exception'):
    """Write full traceback to stderr with each line capped at 200 chars (never dump tokens/config)."""
    raw = traceback.format_exception(type(exc), exc, exc.__traceback__)  # 3-arg form: Python 3.9
    lines = []
    for block in raw:
        for line in block.splitlines():
            lines.append(line[:200])
    text = label + ':\n' + '\n'.join(lines) + '\n'
    try:
        sys.stderr.write(text)
        sys.stderr.flush()
    except Exception:
        pass




def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def pid_alive(pid):
    """True when `pid` belongs to a running process. On error assumes alive (never steal a live lock)."""
    if not _is_int(pid) or pid <= 0:
        return False
    if sys.platform == 'win32':
        import ctypes
        kernel32 = ctypes.windll.kernel32
        # PROCESS_QUERY_LIMITED_INFORMATION; OpenProcess fails with ERROR_INVALID_PARAMETER when dead.
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return kernel32.GetLastError() == 5
        try:
            code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    proc_stat = Path('/proc') / str(pid) / 'stat'
    try:
        tail = proc_stat.read_text(encoding='utf-8', errors='replace').rsplit(')', 1)[1].strip()
        if tail.startswith('Z'):
            return False
    except (OSError, IndexError):
        pass
    return True


class UpdateLock:
    """Exclusive PID lock file `<state_dir>/self-update.lock`.

    A lock whose recorded owner PID is dead is stolen at once; a live owner's lock is NEVER stolen.
    An ownerless/corrupt lock is stolen only once older than `ownerless_stale_s`.
    """

    def __init__(self, path, ownerless_stale_s=OWNERLESS_LOCK_STALE_S, clock=time.time):
        self.path = Path(path)
        self.ownerless_stale_s = ownerless_stale_s
        self.clock = clock
        self.held = False

    def acquire(self):
        for _ in range(4):
            try:
                fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                if not self._steal_if_stale():
                    return False
                continue
            try:
                payload = json.dumps(dict(pid=os.getpid(), at=self.clock())).encode('utf-8')
                os.write(fd, payload)
            finally:
                os.close(fd)
            self.held = True
            return True
        return False

    def _steal_if_stale(self):
        try:
            before = self.path.stat()
            raw = self.path.read_bytes()
        except OSError:
            return False
        pid = None
        try:
            data = json.loads(raw.decode('utf-8'))
            if isinstance(data, dict):
                pid = data.get('pid')
        except (ValueError, UnicodeError):
            pid = None
        if _is_int(pid) and pid > 0:
            if pid_alive(pid):
                return False
            logging.warning('removing orphaned self-update lock: owner pid %d is dead', pid)
        else:
            if self.clock() - before.st_mtime < self.ownerless_stale_s:
                return False
            logging.warning('removing orphaned ownerless self-update lock')
        # Re-check the file is the exact inode we inspected before unlinking.
        try:
            now_st = self.path.stat()
            if (now_st.st_dev, now_st.st_ino) != (before.st_dev, before.st_ino):
                return False
            self.path.unlink()
        except OSError:
            return False
        return True

    def release(self):
        if not self.held:
            return
        self.held = False
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
            if data.get('pid') == os.getpid():
                self.path.unlink()
        except (OSError, ValueError):
            pass

    def __enter__(self):
        if not self.acquire():
            raise SelfUpdateError('lock_held')
        return self

    def __exit__(self, *exc):
        self.release()


class StateStore:
    def __init__(self, path):
        self.path = Path(path)

    def load(self):
        try:
            if self.path.stat().st_size > MAX_STATE_BYTES:
                raise SelfUpdateError('state_file_exceeds_64KiB_bound')
            data = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            data = {}
        except ValueError:
            raise SelfUpdateError('state_file_unreadable_refusing_to_guess')
        if not isinstance(data, dict):
            raise SelfUpdateError('state_file_unreadable_refusing_to_guess')
        data.setdefault('rejected', {})
        data.setdefault('history', [])
        return data

    def save(self, state):
        state['history'] = [dict(h) for h in state.get('history', [])[-MAX_HISTORY:] if isinstance(h, dict)]
        rejected = state.get('rejected') or {}
        items = sorted(rejected.items(), key=lambda kv: kv[1] if isinstance(kv[1], (int, float)) else 0, reverse=True)
        state['rejected'] = {k: v for k, v in items[:MAX_REJECTED]}
        raw = json.dumps(state, sort_keys=True, indent=1)
        if len(raw.encode('utf-8')) > MAX_STATE_BYTES:
            state['history'] = []
            raw = json.dumps(state, sort_keys=True, indent=1)
        if len(raw.encode('utf-8')) > MAX_STATE_BYTES:
            raise SelfUpdateError('state_serialization_exceeds_bound')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + '.tmp-%d' % os.getpid())
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(raw)
        os.replace(str(tmp), str(self.path))


def _hex_key(value, label):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', value.strip()):
        raise SelfUpdateError('invalid_' + label)
    return value.strip().lower()


def resolve_pubkey(su_cfg, state_dir, client, *, persist=True):
    """Pinned release verification key hex. Order: config `update_pubkey` (or `update_pubkey_file`), then pin
    file `<state_dir>/self-update-pubkey`; mismatch fails closed. TOFU only when `trust_on_first_use` is true."""
    config_key = None
    if su_cfg.get('update_pubkey'):
        config_key = _hex_key(su_cfg.get('update_pubkey'), 'update_pubkey_config')
    elif su_cfg.get('update_pubkey_file'):
        try:
            text = Path(su_cfg['update_pubkey_file']).expanduser().read_text(encoding='utf-8').strip()
        except OSError as exc:
            raise SelfUpdateError('update_pubkey_file_unreadable:' + type(exc).__name__)
        config_key = _hex_key(text, 'update_pubkey_file')
    pin_file = Path(state_dir) / 'self-update-pubkey'
    file_key = None
    if pin_file.exists():
        try:
            file_key = _hex_key(pin_file.read_text(encoding='utf-8'), 'pin_file')
        except OSError as exc:
            raise SelfUpdateError('pin_file_unreadable:' + type(exc).__name__)
    if config_key and file_key and config_key != file_key:
        raise SelfUpdateError('pubkey_pin_mismatch')
    key = config_key or file_key
    if key is not None:
        if persist and not pin_file.exists():
            _write_private(pin_file, (key + '\n').encode('ascii'))
        return key
    if not su_cfg.get('trust_on_first_use', False):
        raise SelfUpdateError('pubkey_not_pinned:set_self_update.update_pubkey_or_trust_on_first_use')
    try:
        answer = client.request('worker-releases/pubkey')
    except WorkloadError as exc:
        raise SelfUpdateError('tofu_pubkey_fetch_failed:' + str(exc)[:120])
    if not isinstance(answer, dict) or answer.get('alg') != 'ed25519':
        raise SelfUpdateError('invalid_pubkey_endpoint_answer')
    key = _hex_key(answer.get('public_key'), 'tofu_pubkey')
    if persist:
        _write_private(pin_file, (key + '\n').encode('ascii'))
        logging.warning('TOFU pinned authority worker release key %s... in %s', key[:16], pin_file)
    return key


def _write_private(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp-%d' % os.getpid())
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'wb') as handle:
        handle.write(data)
    os.replace(str(tmp), str(path))


def fetch_verified_manifest(client, pubkey_hex):
    """Return signed manifest dict, or None when the authority has published no release yet (404)."""
    try:
        envelope = client.request('worker-releases/current')
    except WorkloadError as exc:
        if getattr(exc, 'status', None) == 404:
            return None
        raise
    if not isinstance(envelope, dict) or not isinstance(envelope.get('manifest'), dict):
        raise SelfUpdateError('manifest_envelope_invalid')
    if envelope.get('alg') not in (None, 'ed25519'):
        raise SelfUpdateError('manifest_envelope_alg_unsupported')
    sig_hex = envelope.get('signature')
    if not isinstance(sig_hex, str) or not re.fullmatch(r'[0-9a-fA-F]{128}', sig_hex):
        raise SelfUpdateError('manifest_signature_missing_or_invalid')
    manifest = envelope['manifest']
    validate_manifest(manifest)
    if envelope.get('public_key') is not None and str(envelope.get('public_key')).lower() != pubkey_hex.lower():
        raise SelfUpdateError('manifest_public_key_does_not_match_pin')
    ok = ed25519_pure.verify(bytes.fromhex(pubkey_hex), canonical_manifest_bytes(manifest), bytes.fromhex(sig_hex))
    if not ok:
        raise SelfUpdateError('manifest_signature_verification_failed')
    return manifest


def _release_meta(node_py):
    if not node_py:
        return {}
    try:
        meta = json.loads((Path(node_py).parent / 'node-py' / 'RELEASE.json').read_text(encoding='utf-8'))
        return meta if isinstance(meta, dict) else {}
    except (OSError, ValueError):
        return {}


def _is_up_to_date(cur_node_py, manifest):
    if not cur_node_py:
        return False
    meta = _release_meta(cur_node_py)
    if Path(cur_node_py).parent.name != manifest['release'] or meta.get('commit') != manifest['commit']:
        return False
    if meta.get('content_hash') and meta.get('content_hash') != manifest['content_hash']:
        return False
    return True


def default_download_stream(authority, token, edge_key, bundle_url, dest_path, manifest, timeout=60,
                            deadline_s=900, monotonic=time.monotonic, dial_stream=None):
    """Stream the content-addressed bundle over the configured authority connection and verify sha256+size.

    `bundle_url` is validated by `validate_manifest` to be a relative `worker-releases/bundles/<sha>` path,
    so the worker's Bearer token can never be sent to another host chosen by a manifest.
    """
    opener = dial_stream or transport.dial_stream
    full = authority.rstrip('/') + '/v1/workloads/' + bundle_url
    target, path = transport.split_target(full)
    headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/octet-stream'}
    if edge_key:
        headers['X-Edge-Key'] = edge_key
    expected_size = manifest['bundle_size']
    expected_sha = manifest['bundle_sha256']
    deadline = monotonic() + deadline_s
    received = 0
    digest = hashlib.sha256()
    with closing(opener(target, 'GET', path, headers=headers, timeout=timeout)) as resp:
        status = getattr(resp, 'status', 200)
        if status != 200:
            raise SelfUpdateError('bundle_download_http_%s' % status)
        content_length = resp.headers.get('Content-Length') if getattr(resp, 'headers', None) else None
        if content_length is not None:
            try:
                if int(content_length) != expected_size:
                    raise SelfUpdateError('bundle_content_length_header_mismatch')
            except ValueError:
                raise SelfUpdateError('bundle_content_length_header_invalid')
        Path(dest_path).parent.mkdir(parents=True, exist_ok=True)
        with open(dest_path, 'wb') as out:
            while True:
                if monotonic() > deadline:
                    raise SelfUpdateError('bundle_download_deadline_exceeded')
                chunk = resp.read(65536)
                if not chunk:
                    break
                received += len(chunk)
                if received > expected_size:
                    raise SelfUpdateError('bundle_size_mismatch_exceeded_manifest')
                digest.update(chunk)
                out.write(chunk)
    if received != expected_size:
        raise SelfUpdateError('bundle_size_mismatch')
    if digest.hexdigest() != expected_sha:
        raise SelfUpdateError('bundle_sha256_mismatch')
    return str(dest_path)


class SelfUpdater:
    def __init__(self, cfg, config_path, *, backend=None, client=None, runner=None, clock=time.time,
                 monotonic=time.monotonic, sleep=time.sleep, download=None, platform_name=None,
                 unit_dir=None, proc_root=None, registry=None, dial_stream=None):
        if not isinstance(cfg, dict):
            raise SelfUpdateError('worker config must be a JSON object')
        self.cfg = cfg
        self.config_path = Path(config_path).resolve()
        self.state_dir = Path(cfg['state_dir']).expanduser().resolve()
        self.su_cfg = cfg.get('self_update') or {}
        if not isinstance(self.su_cfg, dict) or set(self.su_cfg) - SU_KEYS:
            raise SelfUpdateError('unknown self_update config keys: ' + ','.join(sorted(set(self.su_cfg) - SU_KEYS)))
        if 'verifier_service_name' in self.su_cfg and self.su_cfg['verifier_service_name'] is not None and type(self.su_cfg['verifier_service_name']) is not str:
            raise SelfUpdateError('self_update.verifier_service_name must be a string or null')
        for flag in ('enabled', 'trust_on_first_use', 'override_reconciler', 'respect_device_fences'):
            if flag in self.su_cfg and type(self.su_cfg[flag]) is not bool:
                raise SelfUpdateError('self_update.' + flag + ' must be boolean')
        self.clock = clock
        self.monotonic = monotonic
        self.sleep = sleep
        self.runner = runner or os_backends.default_runner
        if platform_name is None:
            platform_name = 'windows' if sys.platform == 'win32' else sys.platform
        if platform_name == 'win32':
            platform_name = 'windows'
        self.platform_name = platform_name
        self.client = client or WorkloadClient(
            cfg['authority'], cfg['token'], timeout=30, edge_key=cfg.get('edge_key'))
        self.backend = backend if backend is not None else os_backends.make_backend(
            platform_name, self.su_cfg, cfg, runner=self.runner, sleep=self.sleep,
            unit_dir=unit_dir or self.su_cfg.get('unit_dir'), proc_root=proc_root, registry=registry)
        self._download_override = download
        self._dial_stream = dial_stream
        self.state = StateStore(self.state_dir / 'self-update-state.json')
        self._status_mode = None
        self._last_pre_status = None
        self.releases_dir = Path(self.su_cfg['releases_dir']).expanduser().resolve() if self.su_cfg.get('releases_dir') else self._default_releases_dir()
        self.health_timeout = self._num_cfg('health_timeout_seconds', 180, 5, 3600)
        self.rollback_timeout = self._num_cfg('rollback_health_timeout_seconds', 90, 5, 1800)
        self.retry_after = self._num_cfg('retry_after_seconds', 3600, 0, 86400 * 30)
        self.health_poll = self._num_cfg('health_poll_seconds', 2, 0.1, 60)
        self.smoke_timeout = self._num_cfg('smoke_timeout_seconds', SMOKE_TIMEOUT_DEFAULT, 5, 600)

    def _num_cfg(self, key, default, low, high):
        value = self.su_cfg.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
            raise SelfUpdateError('self_update.' + key + ' out of range')
        return value

    def _default_releases_dir(self):
        try:
            cur = self.backend.current_node_py()
        except Exception:
            cur = None
        if cur is not None and Path(cur).parent.name.startswith('livestack-'):
            return Path(cur).parent.parent.resolve()
        if self.platform_name == 'windows':
            return Path(os.environ.get('SystemDrive', 'C:') + '\\yakgrid\\releases')
        home = Path(self.su_cfg['home']).expanduser() if self.su_cfg.get('home') else Path.home()
        return home / '.local' / 'share' / 'livestack-workload-releases'

    # ---- authority status / idle ---------------------------------------------------------

    def _authority_status(self):
        """(mode, data): mode is 'ok', 'unsupported' (404/403 — legacy authority) or 'unavailable' (network)."""
        try:
            data = self.client.request('worker-releases/worker-status')
        except WorkloadError as exc:
            if getattr(exc, 'status', None) in (403, 404):
                return 'unsupported', None
            return 'unavailable', None
        except Exception:
            return 'unavailable', None
        if not isinstance(data, dict):
            return 'unavailable', None
        return 'ok', data

    def _worker_busy(self):
        """(busy_or_unknown_reason_or_None, pre_status_dict). Never treats unknown as idle."""
        if (self.state_dir / 'active.json').exists():
            return 'active_journal_present', None
        mode, data = self._authority_status()
        if mode == 'ok':
            self._last_pre_status = data
            if (data.get('running') or 0) > 0 or data.get('state') == 'running':
                return 'authority_running_attempts', data
            return None, data
        if mode == 'unavailable':
            return 'idle_unknown_authority_unreachable', None
        return None, None

    # ---- smoke / prune -------------------------------------------------------------------

    def _smoke(self, release_dir):
        node_py = Path(release_dir) / 'node-py'
        python = str(Path(self.su_cfg['python']).expanduser()) if self.su_cfg.get('python') else sys.executable
        env = dict(os.environ, PYTHONPATH=str(node_py), PYTHONDONTWRITEBYTECODE='1')
        try:
            code, out, err = self.runner([python, '-B', '-c', SMOKE_CODE, str(node_py / 'livestack_node')],
                                         timeout=self.smoke_timeout, env=env, cwd=str(release_dir))
        except Exception as exc:
            raise SelfUpdateError('smoke_runner_error:' + type(exc).__name__)
        if code != 0:
            tail = (err.strip().splitlines() or out.strip().splitlines() or ['no output'])[-1]
            raise SelfUpdateError('smoke_failed:' + tail[:200])

    def _prune_releases(self, active_dir, previous_dir=None):
        """Keep active + previous (rollback) + at most 1 more `livestack-*` release dirs; never delete active.
        Nor one a running process still imports from: a host's workers share this directory but update
        separately (2026-12-29: one worker's update deleted the release two others ran, and they
        crash-looped on their next restart).

        Strictly best-effort: a stubborn dir logs a warning and never fails a successful update.
        """
        root = Path(self.releases_dir)
        try:
            if not root.is_dir():
                return []
            protected = set()
            for d in (active_dir, previous_dir):
                if d:
                    p = Path(d)
                    if p.is_dir():
                        protected.add(p.resolve())
            cur = self.backend.current_node_py()
            if cur is not None and Path(cur).parent.is_dir():
                protected.add(Path(cur).parent.resolve())
            protected |= _releases_in_use(root)
            candidates = [p for p in root.iterdir()
                          if p.is_dir() and not p.is_symlink() and RELEASE_NAME_RE.fullmatch(p.name)]
            unprotected = [p for p in candidates if p.resolve() not in protected]
            unprotected.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
            extra = max(0, MAX_LOCAL_RELEASES - len([p for p in candidates if p.resolve() in protected]))
            keep = set(protected) | {p.resolve() for p in unprotected[:extra]}
        except OSError as exc:
            logging.warning('self-update release prune scan failed: %s', str(exc)[:160])
            return []
        pruned = []
        attempted = 0
        for path in unprotected:
            try:
                if path.resolve() in keep:
                    continue
                if attempted >= MAX_PRUNE_PER_RUN:
                    break
                attempted += 1
                if _rmtree_best_effort(path):
                    pruned.append(path.name)
            except OSError as exc:
                logging.warning('self-update prune candidate %s failed: %s', str(path)[:200], str(exc)[:160])
        # Clean stale staging directories left by a crashed updater (only when we hold the lock).
        try:
            cutoff = self.clock() - 86400
            removed_stage = 0
            for path in root.iterdir():
                try:
                    if path.name.startswith('.stage-livestack-') and path.is_dir() and not path.is_symlink():
                        if path.stat().st_mtime < cutoff and removed_stage < MAX_PRUNE_PER_RUN:
                            removed_stage += 1
                            _rmtree_best_effort(path)
                except OSError as exc:
                    logging.warning('self-update stale staging cleanup failed for %s: %s', str(path)[:200], str(exc)[:160])
        except OSError as exc:
            logging.warning('self-update stale staging scan failed: %s', str(exc)[:160])
        return pruned

    def _prune_backups(self):
        try:
            root = self.state_dir / 'self-update-backups'
            if not root.is_dir():
                return
            dirs = [p for p in root.iterdir() if p.is_dir() and p.name.startswith('sw-')]
            dirs.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
        except OSError as exc:
            logging.warning('self-update backup prune scan failed: %s', str(exc)[:160])
            return
        for path in dirs[KEEP_BACKUPS:KEEP_BACKUPS + MAX_PRUNE_PER_RUN]:
            try:
                _rmtree_best_effort(path)
            except OSError as exc:
                logging.warning('self-update backup removal failed for %s: %s', str(path)[:200], str(exc)[:160])

    # ---- health --------------------------------------------------------------------------

    def _health_once(self, expected_release, expected_node_py, old_pid, require_authority):
        try:
            if not self.backend.local_healthy(Path(expected_node_py), old_pid=old_pid):
                return False
        except Exception:
            return False
        mode, data = self._authority_status()
        if mode == 'unsupported':
            self._status_mode = 'unsupported'
            return True
        if mode != 'ok':
            return False if require_authority else True
        if not data.get('registered') or not data.get('ready') or not data.get('connected'):
            return False
        age = data.get('last_seen_age_s')
        if age is not None and age > 90:
            return False
        labels = data.get('labels') or {}
        rel_label = labels.get('release')
        if rel_label is not None and rel_label != expected_release:
            return False
        return True

    def _poll_health(self, expected_release, expected_node_py, old_pid=None,
                     timeout_s=180, require_authority=True):
        deadline = self.clock() + timeout_s
        max_rounds = max(1, int(math.ceil(timeout_s / max(self.health_poll, 0.1)))) + 2
        for round_no in range(max_rounds):
            if self._health_once(expected_release, expected_node_py, old_pid, require_authority):
                return True
            remaining = deadline - self.clock()
            if remaining <= 0 or round_no + 1 >= max_rounds:
                break
            self.sleep(min(self.health_poll, max(0.0, remaining)))
        return False

    # ---- state helpers -------------------------------------------------------------------

    def _note_failure(self, state, stage, reason, commit=None):
        now = self.clock()
        state['last_outcome'] = 'failed'
        state['last_stage'] = stage
        state['last_error'] = str(reason)[:300]
        state['last_failure_at'] = now
        if commit and COMMIT_RE.fullmatch(commit):
            rejected = state.setdefault('rejected', {})
            rejected[commit] = now
        state['history'] = (state.get('history') or []) + [
            dict(at=now, outcome='failed', stage=stage, reason=str(reason)[:200], commit=commit)]
        self.state.save(state)

    def _note_deferred(self, state, deferred, extra=None):
        now = self.clock()
        state['last_outcome'] = 'deferred'
        state['last_deferred'] = deferred
        state['last_deferred_at'] = now
        if extra:
            state['last_detail'] = str(extra)[:200]
        self.state.save(state)
        logging.info('worker self-update deferred: %s%s', deferred, (' (%s)' % extra) if extra else '')

    # ---- public entry points -------------------------------------------------------------

    def check(self):
        cur_node_py = self.backend.current_node_py()
        cur_meta = _release_meta(cur_node_py)
        pubkey = resolve_pubkey(self.su_cfg, self.state_dir, self.client, persist=False)
        manifest = fetch_verified_manifest(self.client, pubkey)
        out = dict(current_release=Path(cur_node_py).parent.name if cur_node_py else None,
                   current_commit=cur_meta.get('commit'))
        if manifest is None:
            out.update(outcome='no_release_published', up_to_date=False)
            return out
        current = _is_up_to_date(cur_node_py, manifest)
        out.update(outcome='up_to_date' if current else 'update_available', up_to_date=current,
                   desired_release=manifest['release'], desired_commit=manifest['commit'],
                   bundle_sha256=manifest['bundle_sha256'], bundle_size=manifest['bundle_size'],
                   reconciler_managed=bool(self.backend.reconciler_managed()))
        return out

    def once(self, force=False):
        if not self.su_cfg.get('enabled', False) and not force:
            return dict(outcome='disabled')
        if self.su_cfg.get('kill_file') and Path(self.su_cfg['kill_file']).expanduser().exists():
            return dict(outcome='disabled', reason='kill_file')
        self.state_dir.mkdir(parents=True, exist_ok=True)
        stale_s = self._num_cfg('lock_ownerless_stale_seconds', OWNERLESS_LOCK_STALE_S, 1, 86400 * 7)
        lock = UpdateLock(self.state_dir / 'self-update.lock', ownerless_stale_s=stale_s, clock=self.clock)
        if not lock.acquire():
            logging.info('worker self-update deferred: another updater holds self-update.lock')
            return dict(outcome='deferred', deferred='lock_held')
        try:
            return self._once_locked(force)
        finally:
            lock.release()

    def _once_locked(self, force):
        state = self.state.load()
        pending = state.get('pending')
        if isinstance(pending, dict) and pending.get('receipt'):
            return self._finish_pending(state, pending)

        try:
            pubkey = resolve_pubkey(self.su_cfg, self.state_dir, self.client, persist=True)
            manifest = fetch_verified_manifest(self.client, pubkey)
        except (WorkloadError, SelfUpdateError) as exc:
            self._note_failure(state, 'verify_manifest', str(exc))
            logging.error('worker self-update manifest verification failed: %s', str(exc)[:200])
            raise SelfUpdateError(str(exc)[:200])
        if manifest is None:
            state['last_outcome'] = 'no_release_published'
            state['last_outcome_at'] = self.clock()
            self.state.save(state)
            return dict(outcome='no_release_published')

        commit = manifest['commit']
        if manifest.get('min_version', 1) > SELF_UPDATE_PROTOCOL_VERSION:
            self._note_failure(state, 'manifest', 'min_version_too_high', commit)
            raise SelfUpdateError('manifest_requires_newer_self_update_client')

        cur_node_py = self.backend.current_node_py()
        if not force and _is_up_to_date(cur_node_py, manifest):
            state['current_release'] = manifest['release']
            state['current_commit'] = commit
            state['last_outcome'] = 'up_to_date'
            state['last_outcome_at'] = self.clock()
            (state.get('rejected') or {}).pop(commit, None)
            self.state.save(state)
            return dict(outcome='up_to_date', release=manifest['release'], commit=commit)

        rejected_at = (state.get('rejected') or {}).get(commit)
        now = self.clock()
        if rejected_at and not force and now - rejected_at < self.retry_after:
            wait_s = int(self.retry_after - (now - rejected_at))
            self._note_deferred(state, 'release_recently_failed', 'retry_in_%ds' % wait_s)
            return dict(outcome='deferred', deferred='release_recently_failed', retry_after_s=wait_s)

        if self.backend.reconciler_managed() and not self.su_cfg.get('override_reconciler', False):
            self._note_deferred(state, 'reconciler_managed', os_backends.RECONCILER_DROPIN)
            return dict(outcome='deferred', deferred='reconciler_managed')

        if self.su_cfg.get('respect_device_fences', True):
            fence_reason = self.backend.host_fence_blocker()
            if fence_reason is not None:
                self._note_deferred(state, fence_reason, 'exclusive_device_fence')
                return dict(outcome='deferred', deferred=fence_reason)

        busy_reason, pre_status = self._worker_busy()
        if busy_reason is not None:
            deferred = 'worker_busy' if busy_reason in ('active_journal_present', 'authority_running_attempts') else busy_reason
            self._note_deferred(state, deferred, busy_reason)
            return dict(outcome='deferred', deferred=deferred, reason=busy_reason)

        # 1. Download to a private temp file; verify exact sha256+size BEFORE creating a staging dir.
        tmp_dir = self.state_dir / 'self-update-tmp'
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tar_path = tmp_dir / ('bundle-%d.tar.gz' % os.getpid())
        try:
            self._download(manifest, tar_path)
        except (SelfUpdateError, OSError) as exc:
            reason = str(exc)[:200] if isinstance(exc, SelfUpdateError) else 'download_transport:' + type(exc).__name__
            state['last_outcome'] = 'failed'
            state['last_stage'] = 'download'
            state['last_error'] = reason[:300]
            state['last_failure_at'] = self.clock()
            self.state.save(state)
            logging.error('worker self-update download failed: %s; running release untouched', reason)
            try:
                tar_path.unlink()
            except OSError:
                pass
            raise SelfUpdateError(reason)

        # 2. Extract into a NEW staging dir on the same filesystem as releases_dir, then smoke.
        self.releases_dir.mkdir(parents=True, exist_ok=True)
        staging = self.releases_dir / ('.stage-%s-%d' % (manifest['release'], os.getpid()))
        final = self.releases_dir / manifest['release']
        try:
            if staging.exists():
                _rmtree_best_effort(staging)
            staging.mkdir(parents=True)
            extract_release_tarball(str(tar_path), str(staging), expected_commit=commit,
                                    expected_content_hash=manifest['content_hash'])
            if tree_content_hash(str(staging)) != manifest['content_hash']:
                raise SelfUpdateError('staged_content_hash_mismatch')
            self._smoke(staging)
            if final.exists():
                meta = _release_meta(final / 'node-py')
                if meta.get('commit') != commit or meta.get('content_hash') != manifest['content_hash']:
                    raise SelfUpdateError('release_dir_exists_with_other_content:' + manifest['release'])
                _rmtree_best_effort(staging)
            else:
                os.rename(str(staging), str(final))
        except (WorkloadError, SelfUpdateError, OSError) as exc:
            _rmtree_best_effort(staging)
            self._note_failure(state, 'smoke_or_extract', str(exc), commit)
            logging.error('worker self-update refused before switch (%s); running release untouched', str(exc)[:200])
            raise SelfUpdateError(str(exc)[:200])
        finally:
            try:
                tar_path.unlink()
            except OSError:
                pass

        # 3. Re-verify idle immediately before switching (a job may have arrived during download).
        busy_reason, pre_status = self._worker_busy()
        if busy_reason is not None:
            deferred = 'worker_busy' if busy_reason in ('active_journal_present', 'authority_running_attempts') else busy_reason
            self._note_deferred(state, deferred, busy_reason)
            return dict(outcome='deferred', deferred=deferred, reason=busy_reason)
        if self.su_cfg.get('respect_device_fences', True):
            fence_reason = self.backend.host_fence_blocker()
            if fence_reason is not None:
                self._note_deferred(state, fence_reason, 'exclusive_device_fence_before_switch')
                return dict(outcome='deferred', deferred=fence_reason)

        final_node_py = final / 'node-py'
        prev_np = self.backend.current_node_py() or cur_node_py
        prev_release = Path(prev_np).parent.name if prev_np else None
        old_pid = None
        if self.platform_name == 'linux':
            try:
                props = self.backend._props()
                old_pid = int(props.get('MainPID') or 0) or None
            except Exception:
                old_pid = None
        old_boot = (pre_status or self._last_pre_status or {}).get('boot')
        backup_dir = self.state_dir / 'self-update-backups' / ('sw-%d' % int(now * 1000))
        try:
            receipt = self.backend.prepare(final_node_py, self.config_path, backup_dir)
        except Exception as exc:
            _log_exception(exc, 'self-update prepare_switch failed')
            self._note_failure(state, 'prepare_switch', '%s: %s' % (type(exc).__name__, str(exc)[:200]), commit)
            raise SelfUpdateError('prepare_switch_failed:' + type(exc).__name__)

        pending = dict(release=manifest['release'], commit=commit, content_hash=manifest['content_hash'],
                       bundle_sha256=manifest['bundle_sha256'], node_py=str(final_node_py), previous_release=prev_release,
                       previous_node_py=str(prev_np) if prev_np else None, old_pid=old_pid, old_boot=old_boot,
                       switched_at=self.clock(), receipt=receipt)
        state['pending'] = pending
        state['previous_release'] = prev_release
        state['current_release'] = manifest['release']
        self.state.save(state)   # rollback receipt is durable BEFORE the service is restarted

        try:
            self.backend.restart()
        except Exception as exc:
            return self._rollback(state, pending, 'restart_failed:' + type(exc).__name__)

        if self._poll_health(manifest['release'], final_node_py, old_pid=old_pid,
                             timeout_s=self.health_timeout, require_authority=True):
            state['pending'] = None
            state['last_outcome'] = 'updated'
            state['last_success_at'] = self.clock()
            state['installed_bundle_sha256'] = manifest['bundle_sha256']
            state['current_commit'] = commit
            (state.get('rejected') or {}).pop(commit, None)
            state['history'] = (state.get('history') or []) + [
                dict(at=self.clock(), outcome='updated', release=manifest['release'], commit=commit)]
            self.state.save(state)   # persist pending=None and success BEFORE best-effort cleanup
            pruned = self._prune_releases(final, Path(prev_np).parent if prev_np else None)
            self._prune_backups()
            logging.info('worker self-update: switched to %s (previous %s)', manifest['release'], prev_release)
            return dict(outcome='updated', release=manifest['release'], commit=commit,
                        previous_release=prev_release, pruned=pruned)
        return self._rollback(state, pending, 'health_check_timeout')

    def _download(self, manifest, tar_path):
        if self._download_override is not None:
            self._download_override(manifest['bundle_url'], str(tar_path), manifest)
            # An override (test transport) still goes through exact size+sha verification below.
            _verify_file(tar_path, manifest)
            return
        deadline_s = self._num_cfg('download_timeout_seconds', 900, 10, 7200)
        http_timeout = self._num_cfg('http_timeout_seconds', 60, 5, 600)
        default_download_stream(self.cfg['authority'], self.cfg['token'], self.cfg.get('edge_key'),
                                manifest['bundle_url'], str(tar_path), manifest, timeout=http_timeout,
                                deadline_s=deadline_s, monotonic=self.monotonic,
                                dial_stream=self._dial_stream)

    def _finish_pending(self, state, pending):
        # Resumed after an updater interruption: give the new process a short fresh window, else roll back.
        remaining = min(self.health_timeout, max(30.0, self.health_timeout / 2))
        if self._poll_health(pending['release'], Path(pending['node_py']), old_pid=pending.get('old_pid'),
                             timeout_s=remaining, require_authority=True):
            state['pending'] = None
            state['last_outcome'] = 'updated'
            state['recovered_pending'] = True
            if pending.get('bundle_sha256'):
                state['installed_bundle_sha256'] = pending['bundle_sha256']
            self.state.save(state)   # clear pending durably BEFORE best-effort cleanup
            prev_dir = Path(pending['previous_node_py']).parent if pending.get('previous_node_py') else None
            pruned = self._prune_releases(Path(pending['node_py']).parent, prev_dir)
            self._prune_backups()
            return dict(outcome='updated', release=pending['release'], recovered_pending=True, pruned=pruned)
        return self._rollback(state, pending, 'pending_verify_failed_after_restart')

    def _rollback(self, state, pending, reason):
        failed_commit = pending.get('commit')
        restored_release = pending.get('previous_release')
        restored_node_py = pending.get('previous_node_py')
        rollback_ok = False
        try:
            self.backend.restore(pending['receipt'])
            self.backend.restart()
            if restored_node_py and restored_release:
                rollback_ok = self._poll_health(restored_release, Path(restored_node_py),
                                               timeout_s=self.rollback_timeout, require_authority=False)
            else:
                rollback_ok = self.backend.local_healthy(Path(restored_node_py), old_pid=None) if restored_node_py else False
        except Exception as exc:
            _log_exception(exc, 'self-update rollback error')
            logging.critical('self-update rollback error: %s: %s', type(exc).__name__, str(exc)[:200])
            rollback_ok = False
        state['pending'] = None
        state['last_outcome'] = 'rolled_back' if rollback_ok else 'rollback_failed'
        state['last_error'] = (reason + '; restored previous release')[:300] if rollback_ok else (reason + '; ROLLBACK FAILED')[:300]
        state['last_failure_at'] = self.clock()
        if failed_commit:
            rejected = state.setdefault('rejected', {})
            rejected[failed_commit] = self.clock()
        state['history'] = (state.get('history') or []) + [
            dict(at=self.clock(), outcome=state['last_outcome'], failed_release=pending.get('release'),
                 restored_release=restored_release, reason=reason[:160])]
        self.state.save(state)
        if rollback_ok:
            logging.error('worker self-update failed (%s): rolled back to %s', reason, restored_release)
        else:
            state['needs_operator'] = True
            self.state.save(state)
            logging.critical('worker self-update ROLLBACK FAILED after %s: manual intervention required on %s',
                             reason, restored_release)
        return dict(outcome='rolled_back' if rollback_ok else 'rollback_failed',
                    failed_release=pending.get('release'), restored_release=restored_release, reason=reason)


def _verify_file(path, manifest):
    p = Path(path)
    size = p.stat().st_size if p.exists() else -1
    if size != manifest['bundle_size']:
        raise SelfUpdateError('bundle_size_mismatch')
    digest = hashlib.sha256()
    with open(p, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b''):
            digest.update(chunk)
    if digest.hexdigest() != manifest['bundle_sha256']:
        raise SelfUpdateError('bundle_sha256_mismatch')


SUCCESS_OUTCOMES = {'updated', 'up_to_date', 'deferred', 'disabled', 'no_release_published'}


def _exit_code(result):
    return 0 if result.get('outcome') in SUCCESS_OUTCOMES else 1


def daemon_loop(updater, sleep=time.sleep, max_ticks=None):
    ticks = 0
    while True:
        try:
            result = updater.once()
        except Exception as exc:  # one failed tick must never kill a long-running daemon loop
            _log_exception(exc, 'self-update daemon tick failed')
            result = dict(outcome='failed', reason='%s: %s' % (type(exc).__name__, str(exc)[:160]))
        logging.info('worker self-update tick: %s', json.dumps(result, sort_keys=True))
        ticks += 1
        if max_ticks is not None and ticks >= max_ticks:
            return ticks
        interval = updater.su_cfg.get('interval_seconds', 900)
        if isinstance(interval, bool) or not isinstance(interval, (int, float)):
            interval = 900
        sleep(max(60.0, min(86400.0, float(interval))))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--config', required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check', action='store_true', help='report current vs desired release; change nothing')
    mode.add_argument('--once', action='store_true', help='run one self-update pass')
    mode.add_argument('--daemon', action='store_true', help='run self-update passes on interval_seconds')
    parser.add_argument('--force', action='store_true',
                        help='with --once: update even if up to date or in failure backoff')
    parser.add_argument('--platform', choices=('linux', 'darwin', 'windows'),
                        help='override platform backend selection (diagnostic use)')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s', stream=sys.stderr)
    try:
        cfg_path = Path(args.config).expanduser().resolve()
        cfg = json.loads(cfg_path.read_text(encoding='utf-8'))
        updater = SelfUpdater(cfg, cfg_path, platform_name=args.platform)
        if args.check:
            result = updater.check()
            print(json.dumps(result, sort_keys=True))
            return 0
        if args.daemon:
            daemon_loop(updater)
            return 0
        try:
            result = updater.once(force=args.force)
        except Exception as exc:
            _log_exception(exc, 'self-update --once failed')
            result = dict(outcome='failed', reason='%s: %s' % (type(exc).__name__, str(exc)[:200]))
        print(json.dumps(result, sort_keys=True))
        return _exit_code(result)
    except Exception as exc:  # CLI boundary: named failure on stdout, non-zero exit, never echo config/token
        _log_exception(exc, 'self-update CLI failed')
        print(json.dumps(dict(outcome='failed', reason='%s: %s' % (type(exc).__name__, str(exc)[:200])), sort_keys=True))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
