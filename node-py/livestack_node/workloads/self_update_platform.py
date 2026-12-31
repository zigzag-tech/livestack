"""Topology backends for worker self-update: switch pointer, restart, restore pointer, local health.

Pure stdlib, Python 3.9+. Never imports `winreg` or third-party modules at import time. All process
execution goes through `runner(argv, timeout=..., env=None, cwd=None) -> (code, out, err)` and Windows
registry access through an injected `winreg`-compatible object so tests run the real pointer/backup/
restore code on any OS against temp dirs and a fake registry.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import plistlib
import re
import stat
import subprocess
import time

SELF_UPDATE_DROPIN = '~self-update-release.conf'
RECONCILER_DROPIN = '~rollout-release.conf'


class PlatformError(Exception):
    pass


def default_runner(argv, timeout=60, env=None, cwd=None):
    try:
        done = subprocess.run(argv, capture_output=True, timeout=timeout, env=env, cwd=cwd)
    except subprocess.TimeoutExpired:
        raise PlatformError('command timed out: ' + str(argv[0]))
    except OSError as exc:
        raise PlatformError('command could not start (%s): %s' % (argv[0], type(exc).__name__))
    return done.returncode, done.stdout.decode('utf-8', 'replace'), done.stderr.decode('utf-8', 'replace')


def replace_node_py(pythonpath, new_node_py, sep):
    """Replace the single `<release>/node-py` entry of PYTHONPATH, preserving other entries (e.g. `_deps`)."""
    parts = [p for p in (pythonpath or '').split(sep) if p]
    found = [i for i, p in enumerate(parts) if p.replace('\\', '/').rstrip('/').endswith('/node-py')]
    new_entry = str(new_node_py)
    if len(found) > 1:
        raise PlatformError('pythonpath_has_multiple_node_py_entries')
    if not found:
        return sep.join([new_entry] + parts)
    parts[found[0]] = new_entry
    return sep.join(parts)


def node_py_of(pythonpath, sep):
    for part in (pythonpath or '').split(sep):
        if part and part.replace('\\', '/').rstrip('/').endswith('/node-py'):
            return Path(part)
    return None


def release_name_of(node_py):
    if not node_py:
        return None
    return Path(node_py).parent.name


def _atomic_write(path, data, mode=0o644):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp-%d' % os.getpid())
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp), str(path))
    finally:
        if tmp.exists():
            tmp.unlink()


def _parse_props(text):
    props = {}
    for line in (text or '').splitlines():
        if '=' in line:
            key, value = line.split('=', 1)
            props[key.strip()] = value.strip()
    return props


class LinuxSystemdBackend:
    """User systemd unit; managed drop-in `~self-update-release.conf` (sorts after `zz-*` and after
    `~rollout-release.conf` because `s` > `r` in ASCII). Runs from its OWN updater timer/service unit,
    so `systemctl --user restart <worker unit>` does not kill the updater mid-verify."""

    kind = 'linux'

    def __init__(self, unit=None, unit_dir=None, runner=None, proc_root=None, home=None):
        self.runner = runner or default_runner
        self.home = Path(home).expanduser() if home else Path.home()
        self.unit = unit or 'livestack-workload-worker.service'
        if not self.unit.endswith('.service'):
            self.unit += '.service'
        self.unit_dir = Path(unit_dir).expanduser() if unit_dir else self.home / '.config' / 'systemd' / 'user'
        self.dropin_dir = self.unit_dir / (self.unit + '.d')
        self.managed = self.dropin_dir / SELF_UPDATE_DROPIN
        self.reconciler_dropin = self.dropin_dir / RECONCILER_DROPIN
        self.proc_root = Path(proc_root) if proc_root else Path('/proc')

    def _systemctl(self, *args, timeout=60):
        return self.runner(['systemctl', '--user', *args], timeout=timeout)

    def reconciler_managed(self):
        return self.reconciler_dropin.exists()

    def host_fence_blocker(self):
        """Linux exclusive device lease fence (`host_release.device_fences`): None when clear, else reason."""
        from .host_release import device_fences, fence_failure
        failure = fence_failure(device_fences())
        return failure[0] if failure else None

    def _props(self):
        code, out, err = self._systemctl('show', self.unit, '-p', 'ActiveState', '-p', 'SubState',
                                         '-p', 'MainPID', '-p', 'Environment')
        return _parse_props(out) if code == 0 else {}

    def effective_pythonpath(self):
        env = self._props().get('Environment', '')
        found = re.findall(r'(?:^|\s)"?PYTHONPATH=([^"\s]*)', env)
        if found:
            return found[-1]
        if self.managed.exists():
            text = self.managed.read_text(encoding='utf-8')
            m = re.search(r'^Environment="?PYTHONPATH=([^"\n]*)"?$', text, re.M)
            if m:
                return m.group(1)
        return ''

    def running_pythonpath(self, pid):
        try:
            raw = (self.proc_root / str(int(pid)) / 'environ').read_bytes()
        except (OSError, ValueError):
            return None
        for item in raw.split(b'\0'):
            if item.startswith(b'PYTHONPATH='):
                return item[len(b'PYTHONPATH='):].decode('utf-8', 'replace')
        return None

    def current_node_py(self):
        props = self._props()
        pid = int(props.get('MainPID') or 0)
        running = self.running_pythonpath(pid) if pid > 1 else None
        return node_py_of(running or self.effective_pythonpath(), ':')

    def prepare(self, new_node_py, config_path, backup_dir):
        backup_dir = Path(backup_dir)
        backup_dir.mkdir(parents=True, exist_ok=True)
        previous_bytes = self.managed.read_bytes() if self.managed.exists() else None
        backup_file = None
        if previous_bytes is not None:
            backup_file = backup_dir / 'previous-dropin.conf'
            backup_file.write_bytes(previous_bytes)
        props = self._props()
        old_effective = self.effective_pythonpath()
        old_pid = int(props.get('MainPID') or 0) or None
        new_value = replace_node_py(old_effective, new_node_py, ':')
        try:
            _atomic_write(self.managed,
                          ('[Service]\n# livestack self-update\nEnvironment=PYTHONPATH=%s\n' % new_value).encode('utf-8'),
                          0o644)
            code, out, err = self._systemctl('daemon-reload')
            if code != 0:
                raise PlatformError('systemd daemon-reload failed: ' + (err or out)[-160:])
        except Exception:
            self._restore_dropin_file(previous_bytes)
            self._systemctl('daemon-reload')
            raise
        return dict(kind=self.kind, previous_pythonpath=old_effective,
                    previous_node_py_path=str(node_py_of(old_effective, ':') or ''),
                    previous_dropin_backup=str(backup_file) if backup_file else None, old_pid=old_pid)

    def _restore_dropin_file(self, previous_bytes):
        if previous_bytes is None:
            try:
                self.managed.unlink()
            except FileNotFoundError:
                pass
        else:
            _atomic_write(self.managed, previous_bytes, 0o644)

    def restore(self, receipt):
        previous_bytes = None
        backup = receipt.get('previous_dropin_backup')
        if backup and Path(backup).is_file():
            previous_bytes = Path(backup).read_bytes()
        self._restore_dropin_file(previous_bytes)
        code, out, err = self._systemctl('daemon-reload')
        if code != 0:
            raise PlatformError('daemon-reload failed during restore: ' + (err or out)[-160:])

    def restart(self):
        code, out, err = self._systemctl('restart', self.unit, timeout=120)
        if code != 0:
            raise PlatformError('worker unit restart failed: ' + (err or out)[-160:])

    def local_healthy(self, expected_node_py, old_pid=None):
        props = self._props()
        if props.get('ActiveState') != 'active' or props.get('SubState') not in ('running', None, ''):
            return False
        pid = int(props.get('MainPID') or 0)
        if pid <= 1 or (old_pid is not None and pid == int(old_pid)):
            return False
        running = self.running_pythonpath(pid)
        py = running if running is not None else self.effective_pythonpath()
        got = node_py_of(py, ':')
        return got is not None and os.path.normpath(str(got)) == os.path.normpath(str(expected_node_py))


class DarwinLaunchdBackend:
    """launchd LaunchAgent; PYTHONPATH in plist EnvironmentVariables. Bootout + bootstrap (never
    kickstart, which reuses launchd's cached plist). Runs from a separate self-update LaunchAgent."""

    kind = 'darwin'

    def __init__(self, label=None, plist_path=None, runner=None, uid=None, home=None):
        self.runner = runner or default_runner
        self.home = Path(home).expanduser() if home else Path.home()
        if not label:
            if not plist_path:
                raise PlatformError('launchd_label is required for self_update on macOS')
            label = Path(plist_path).stem
        self.label = label
        self.plist_path = Path(plist_path).expanduser() if plist_path else self.home / 'Library' / 'LaunchAgents' / (label + '.plist')
        self.uid = int(uid) if uid is not None else (os.getuid() if hasattr(os, 'getuid') else 501)

    def reconciler_managed(self):
        return False

    def host_fence_blocker(self):
        return None

    def _read_plist(self):
        try:
            with open(self.plist_path, 'rb') as handle:
                return plistlib.load(handle)
        except (OSError, ValueError, plistlib.InvalidFileException) as exc:
            raise PlatformError('worker launchd plist unreadable: ' + type(exc).__name__)

    def current_pythonpath(self):
        data = self._read_plist()
        return (data.get('EnvironmentVariables') or {}).get('PYTHONPATH', '')

    def current_node_py(self):
        return node_py_of(self.current_pythonpath(), ':')

    def prepare(self, new_node_py, config_path, backup_dir):
        backup_dir = Path(backup_dir)
        backup_dir.mkdir(parents=True, exist_ok=True)
        original = self.plist_path.read_bytes()
        backup_file = backup_dir / 'previous-worker.plist'
        backup_file.write_bytes(original)
        data = self._read_plist()
        env = dict(data.get('EnvironmentVariables') or {})
        old_py = env.get('PYTHONPATH', '')
        env['PYTHONPATH'] = replace_node_py(old_py, new_node_py, ':')
        data['EnvironmentVariables'] = env
        raw = plistlib.dumps(data, fmt=plistlib.FMT_XML, sort_keys=True)
        mode = stat.S_IMODE(self.plist_path.stat().st_mode)
        try:
            _atomic_write(self.plist_path, raw, mode)
        except Exception:
            _atomic_write(self.plist_path, original, mode)
            raise
        return dict(kind=self.kind, previous_plist_backup=str(backup_file), previous_pythonpath=old_py,
                    previous_node_py_path=str(node_py_of(old_py, ':') or ''), old_pid=None)

    def restore(self, receipt):
        backup = Path(receipt['previous_plist_backup'])
        mode = stat.S_IMODE(self.plist_path.stat().st_mode) if self.plist_path.exists() else 0o644
        _atomic_write(self.plist_path, backup.read_bytes(), mode)

    def restart(self):
        target = 'gui/%d/%s' % (self.uid, self.label)
        self.runner(['launchctl', 'bootout', target], timeout=60)
        code, out, err = self.runner(['launchctl', 'bootstrap', 'gui/%d' % self.uid, str(self.plist_path)], timeout=60)
        if code != 0:
            raise PlatformError('launchctl bootstrap failed: ' + (err or out)[-160:])

    def local_healthy(self, expected_node_py, old_pid=None):
        try:
            got = self.current_node_py()
        except PlatformError:
            return False
        if got is None or os.path.normpath(str(got)) != os.path.normpath(str(expected_node_py)):
            return False
        code, out, _err = self.runner(['launchctl', 'print', 'gui/%d/%s' % (self.uid, self.label)], timeout=15)
        if code != 0:
            return False
        m = re.search(r'^\s*pid\s*=\s*(\d+)', out, re.M)
        pid = int(m.group(1)) if m else None
        if pid is not None and old_pid is not None and pid == int(old_pid):
            return False
        if 'state = running' in out or pid:
            return True
        return False


_UNSET = object()


def _env_with_pythonpath(entries, pythonpath):
    """REG_MULTI_SZ Environment entries with PYTHONPATH set to `pythonpath`, other entries kept in order."""
    out = []
    replaced = False
    for entry in entries:
        if entry.upper().startswith('PYTHONPATH='):
            if not replaced:
                out.append('PYTHONPATH=' + pythonpath)
                replaced = True
        else:
            out.append(entry)
    if not replaced:
        out.insert(0, 'PYTHONPATH=' + pythonpath)
    return out


class WindowsScmBackend:
    """Native Windows SCM worker + compilation verifier services.

    Release pointer for each service is REG_MULTI_SZ `Environment` (`PYTHONPATH=...`) under
    HKLM\\SYSTEM\\CurrentControlSet\\Services\\<service>. Also rewrites worker config JSON
    `yakgrid.probe.v1` argv paths and `labels.release` (config backed up first). The verifier's
    own JSON config (journal, pipe, tokens) is NEVER read or modified.

    When a `verifier_service_name` is configured (default `LivestackCompilationVerifier`; None or
    empty disables) AND that service is installed, switch co-switches BOTH services to the same
    release PYTHONPATH, restarts in order stop worker -> stop verifier -> start verifier -> start
    worker, checks BOTH RUNNING on the target PYTHONPATH in `local_healthy`, and rollback restores
    and restarts BOTH the same way. Updater runs from a separate Scheduled Task (SYSTEM)."""

    kind = 'windows'

    def __init__(self, service_name='LivestackWorkloadWorker',
                 verifier_service_name='LivestackCompilationVerifier',
                 runner=None, registry=None, sleep=None, stop_timeout_seconds=45):
        self.runner = runner or default_runner
        self.service_name = service_name or 'LivestackWorkloadWorker'
        self.verifier_service_name = verifier_service_name if verifier_service_name else None
        self._active_verifier = _UNSET
        self.sleep = sleep or time.sleep
        self.stop_timeout_seconds = max(1, int(stop_timeout_seconds))
        if registry is None:
            if os.name != 'nt':
                raise PlatformError('winreg registry adapter is required for Windows self-update')
            import winreg
            registry = winreg
        self.registry = registry
        self.HKLM = getattr(registry, 'HKEY_LOCAL_MACHINE', 0x80000002)
        self.REG_MULTI_SZ = getattr(registry, 'REG_MULTI_SZ', 7)
        self.KEY_READ = getattr(registry, 'KEY_READ', 0x20019)
        self.KEY_WRITE = getattr(registry, 'KEY_SET_VALUE', 0x0002) | getattr(registry, 'KEY_QUERY_VALUE', 0x0001)
        self.KEY_64 = getattr(registry, 'KEY_WOW64_64KEY', 0x100)

    def _subpath(self, service):
        return r'SYSTEM\CurrentControlSet\Services\%s' % service

    def reconciler_managed(self):
        return False

    def host_fence_blocker(self):
        return None

    def _read_env(self, service=None):
        key = self.registry.OpenKey(self.HKLM, self._subpath(service or self.service_name), 0,
                                    self.KEY_READ | self.KEY_64)
        try:
            value, _kind = self.registry.QueryValueEx(key, 'Environment')
        except FileNotFoundError:
            return []
        finally:
            self.registry.CloseKey(key)
        return [str(v) for v in value] if isinstance(value, (list, tuple)) else [str(value)]

    def _write_env(self, entries, service=None):
        key = self.registry.OpenKey(self.HKLM, self._subpath(service or self.service_name), 0,
                                    self.KEY_WRITE | self.KEY_64)
        try:
            self.registry.SetValueEx(key, 'Environment', 0, self.REG_MULTI_SZ, list(entries))
        finally:
            self.registry.CloseKey(key)

    def _pythonpath_from_env(self, entries):
        found = [e.split('=', 1)[1] for e in entries if e.upper().startswith('PYTHONPATH=')]
        return found[-1] if found else ''

    def current_pythonpath(self):
        return self._pythonpath_from_env(self._read_env())

    def current_node_py(self):
        return node_py_of(self.current_pythonpath(), ';')

    def _service_exists(self, name):
        code, out, err = self.runner(['sc.exe', 'query', name], timeout=15)
        if code == 0:
            return True
        combined = (out + err).lower()
        if code == 1060 or '1060' in str(code) or '1060' in combined or 'does not exist' in combined:
            return False
        raise PlatformError('service_query_failed:%s (exit %s)' % (name, code))

    def _verifier_target(self):
        """Active verifier service name to co-switch, or None (disabled or not installed)."""
        if self._active_verifier is not _UNSET:
            return self._active_verifier
        name = self.verifier_service_name
        if name and self._service_exists(name):
            self._active_verifier = name
        else:
            if name:
                logging.info('self_update: verifier service %s is not installed; worker-only switch', name)
            self._active_verifier = None
        return self._active_verifier

    @staticmethod
    def _update_config_bytes(raw, old_node_py, new_node_py, release_name):
        body = json.loads(raw.decode('utf-8'))
        if not isinstance(body, dict):
            raise PlatformError('worker config JSON is not an object')
        old_np = str(old_node_py) if old_node_py else None
        new_np = str(new_node_py)
        old_variants = [v for v in {old_np, old_np.replace('/', '\\'), old_np.replace('\\', '/')} if v] if old_np else []

        def rewrite(value):
            if not isinstance(value, str):
                return value
            for old_v in old_variants:
                if old_v and old_v in value:
                    sep_style = '\\' if '\\' in old_v else '/'
                    new_v = new_np.replace('/', '\\') if sep_style == '\\' else new_np.replace('\\', '/')
                    return value.replace(old_v, new_v)
            return value

        handlers = body.get('handlers') or {}
        probe = handlers.get('yakgrid.probe.v1')
        if isinstance(probe, dict) and isinstance(probe.get('argv'), list):
            probe['argv'] = [rewrite(a) for a in probe['argv']]
        labels = body.get('labels')
        if isinstance(labels, dict) and 'release' in labels and release_name:
            labels['release'] = release_name
        return (json.dumps(body, indent=1, sort_keys=True) + '\n').encode('utf-8')

    def prepare(self, new_node_py, config_path, backup_dir):
        if str(new_node_py).replace('\\', '/').rstrip('/').split('/')[-1].lower() != 'node-py':
            raise PlatformError('windows self-update target must be a node-py directory')
        backup_dir = Path(backup_dir)
        backup_dir.mkdir(parents=True, exist_ok=True)
        old_env = self._read_env(self.service_name)
        env_backup = backup_dir / 'previous-service-env.json'
        env_backup.write_text(json.dumps(old_env), encoding='utf-8')
        config_path = Path(config_path)
        old_config_bytes = config_path.read_bytes()
        config_backup = backup_dir / 'worker-config.json'
        config_backup.write_bytes(old_config_bytes)
        config_mode = stat.S_IMODE(config_path.stat().st_mode)
        old_py = self._pythonpath_from_env(old_env)
        old_np = node_py_of(old_py, ';')
        new_py = replace_node_py(old_py, new_node_py, ';')
        new_env = _env_with_pythonpath(old_env, new_py)
        release_name = Path(str(new_node_py)).parent.name

        verifier = self._verifier_target()   # sets self._active_verifier for restart/local_healthy/restore
        old_v_env = None
        v_env_backup = None
        new_v_env = None
        if verifier is not None:
            old_v_env = self._read_env(verifier)
            v_env_backup = backup_dir / 'previous-verifier-env.json'
            v_env_backup.write_text(json.dumps(old_v_env), encoding='utf-8')
            v_old_py = self._pythonpath_from_env(old_v_env)
            new_v_env = _env_with_pythonpath(old_v_env, replace_node_py(v_old_py, new_node_py, ';'))

        try:
            self._write_env(new_env, self.service_name)
            if verifier is not None:
                self._write_env(new_v_env, verifier)
            updated_config = self._update_config_bytes(old_config_bytes, old_np, str(new_node_py), release_name)
            _atomic_write(config_path, updated_config, config_mode)
        except Exception as exc:
            try:
                self._write_env(old_env, self.service_name)
                if verifier is not None and old_v_env is not None:
                    self._write_env(old_v_env, verifier)
                _atomic_write(config_path, old_config_bytes, config_mode)
            except Exception as restore_error:
                raise PlatformError('prepare failed and restore failed: ' + type(restore_error).__name__)
            raise exc
        # Staging and final release dirs are direct children of releases_dir (parent of <release>/node-py):
        # both inherit the release store's ACL (e.g. C:\yakgrid\releases Users/service RX), never a SYSTEM-only dir.
        logging.info('self_update windows: staged release under %s; worker services switched: %s',
                     Path(str(new_node_py)).parent.parent,
                     [s for s in (self.service_name, verifier) if s])
        return dict(kind=self.kind, previous_env_backup=str(env_backup),
                    previous_config_backup=str(config_backup), config_path=str(config_path), config_mode=config_mode,
                    verifier_service_name=verifier,
                    previous_verifier_env_backup=str(v_env_backup) if v_env_backup else None,
                    previous_pythonpath=old_py, previous_node_py_path=str(old_np) if old_np else '', old_pid=None)

    def restore(self, receipt):
        self._active_verifier = receipt.get('verifier_service_name')
        old_env = json.loads(Path(receipt['previous_env_backup']).read_text(encoding='utf-8'))
        self._write_env(old_env, self.service_name)
        verifier = receipt.get('verifier_service_name')
        if verifier and receipt.get('previous_verifier_env_backup'):
            old_v_env = json.loads(Path(receipt['previous_verifier_env_backup']).read_text(encoding='utf-8'))
            self._write_env(old_v_env, verifier)
        config_backup = Path(receipt['previous_config_backup'])
        mode = receipt.get('config_mode', 0o600)
        _atomic_write(receipt['config_path'], config_backup.read_bytes(), mode)

    def _stop_service(self, name):
        self.runner(['sc.exe', 'stop', name], timeout=60)
        # Poll up to stop_timeout_seconds for STOPPED (1062 = already not running). Never proceed to
        # start while an old service process may still be running.
        for _ in range(self.stop_timeout_seconds):
            qcode, qout, _qerr = self.runner(['sc.exe', 'query', name], timeout=15)
            if 'STOPPED' in qout or '1062' in qout or qcode == 1062:
                return
            self.sleep(1)
        raise PlatformError('service_stop_timeout:' + name)

    def _start_service(self, name):
        code, out, err = self.runner(['sc.exe', 'start', name], timeout=60)
        for _ in range(30):
            qcode, qout, _qerr = self.runner(['sc.exe', 'query', name], timeout=15)
            if qcode == 0 and 'RUNNING' in qout:
                return
            self.sleep(1)
        raise PlatformError('service_start_failed:%s:%s' % (name, (err or out)[-120:]))

    def restart(self):
        """Stop worker -> stop verifier -> start verifier -> start worker."""
        verifier = self._verifier_target()
        self._stop_service(self.service_name)
        if verifier is not None:
            self._stop_service(verifier)
        if verifier is not None:
            self._start_service(verifier)
        self._start_service(self.service_name)

    def _service_on_pythonpath(self, service, expected_node_py):
        got = node_py_of(self._pythonpath_from_env(self._read_env(service)), ';')
        if got is None:
            return False
        if os.path.normpath(str(got)).replace('/', '\\').lower() != os.path.normpath(str(expected_node_py)).replace('/', '\\').lower():
            return False
        code, out, _err = self.runner(['sc.exe', 'query', service], timeout=15)
        return code == 0 and 'RUNNING' in out

    def local_healthy(self, expected_node_py, old_pid=None):
        if not self._service_on_pythonpath(self.service_name, expected_node_py):
            return False
        verifier = self._verifier_target()
        if verifier is not None and not self._service_on_pythonpath(verifier, expected_node_py):
            return False
        return True


def make_backend(platform_name, su_cfg, cfg, runner=None, sleep=None, unit_dir=None, proc_root=None, registry=None):
    home = su_cfg.get('home')
    if platform_name == 'linux':
        unit = su_cfg.get('unit') or cfg.get('systemd_unit') or os.environ.get('LIVESTACK_WORKER_UNIT')
        return LinuxSystemdBackend(unit=unit, unit_dir=su_cfg.get('unit_dir') or unit_dir, runner=runner,
                                   proc_root=proc_root, home=home)
    if platform_name == 'darwin':
        return DarwinLaunchdBackend(label=su_cfg.get('launchd_label'), plist_path=su_cfg.get('plist'),
                                    runner=runner, uid=su_cfg.get('uid'), home=home)
    if platform_name == 'windows':
        return WindowsScmBackend(service_name=su_cfg.get('service_name', 'LivestackWorkloadWorker'),
                                 verifier_service_name=su_cfg.get('verifier_service_name', 'LivestackCompilationVerifier'),
                                 runner=runner, registry=registry, sleep=sleep)
    raise PlatformError('unsupported self-update platform: ' + str(platform_name))
