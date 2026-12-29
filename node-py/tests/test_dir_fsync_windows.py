"""Directory-fsync Windows safety: fsutil.fsync_dir skips directory os.open on os.name == 'nt'.

Tests replace the module-global `os` binding inside `fsutil` ONLY (never global `os.name`, which would
confuse `pathlib`), so they run deterministically on Linux, macOS and Windows on Python 3.9+.
"""
import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import types

import pytest

from livestack_node.workloads import fsutil, handler_installer, supervision, task_environments
from livestack_node.workloads.input_cache import InputCache
from livestack_node.workloads.model import WorkloadError

NODE_PY = Path(__file__).resolve().parents[1]


class FakeOs:
    """Module-level `os` stand-in: `.name` is 'nt' or 'posix', `.open` is controlled per test."""

    def __init__(self, name, open_func):
        self.name = name
        self._open = open_func

    def __getattr__(self, attr):
        return getattr(os, attr)

    def open(self, path, flags, *args, **kwargs):
        return self._open(path, flags, *args, **kwargs)


def _forbid_dir_open(calls):
    def fake_open(path, flags, *args, **kwargs):
        calls.append(os.fspath(path))
        if os.path.isdir(path):
            raise PermissionError(13, 'Permission denied (simulated Windows dir open)', os.fspath(path))
        return os.open(path, flags, *args, **kwargs)
    return fake_open


def test_fsync_dir_nt_skips_without_calling_os_open(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(fsutil, 'os', FakeOs('nt', _forbid_dir_open(calls)))
    assert fsutil.fsync_dir(tmp_path) is None
    assert calls == [], 'fsync_dir called os.open on a Windows directory'


def test_fsync_dir_posix_syncs_real_dir_and_propagates_open_errors(tmp_path, monkeypatch):
    real_open, real_fsync, real_close = os.open, os.fsync, os.close
    events = []

    def tracked_open(path, flags, *a, **kw):
        fd = real_open(path, flags, *a, **kw)
        events.append(('open', os.fspath(path), fd))
        return fd

    fake = FakeOs('posix', tracked_open)
    fake.fsync = lambda fd: (events.append(('fsync', fd)), real_fsync(fd))[1]
    fake.close = lambda fd: (events.append(('close', fd)), real_close(fd))[1]
    monkeypatch.setattr(fsutil, 'os', fake)
    fsutil.fsync_dir(tmp_path)
    assert events[0][0] == 'open' and events[0][1] == os.fspath(tmp_path)
    assert [e[0] for e in events] == ['open', 'fsync', 'close']
    assert events[1][1] == events[2][1] == events[0][2]

    # POSIX directory fsync failure is NEVER swallowed (only Windows skips).
    monkeypatch.setattr(fsutil, 'os', FakeOs('posix', _forbid_dir_open([])))
    with pytest.raises(PermissionError):
        fsutil.fsync_dir(tmp_path)


def test_handler_commit_pointer_succeeds_on_nt_dir_eacces_and_fails_closed_on_posix_eacces(tmp_path, monkeypatch):
    store = handler_installer.HandlerPackageStore(tmp_path / 'handler-releases', {}, {})
    # Windows: directory os.open always raises PermissionError even though ACL allows it; commit still succeeds.
    calls = []
    monkeypatch.setattr(fsutil, 'os', FakeOs('nt', _forbid_dir_open(calls)))
    store.commit_pointer(7, {})
    assert calls == [], 'commit_pointer tried to open the directory on Windows'
    assert store.read_pointer() == {'generation': 7, 'defaults': {}}

    # POSIX: same EACCES on directory open is a real durability failure and must propagate.
    monkeypatch.setattr(fsutil, 'os', FakeOs('posix', _forbid_dir_open([])))
    with pytest.raises(PermissionError):
        store.commit_pointer(8, {})
    # os.replace already committed generation 8 before directory fsync ran; the fsync error is loud, not silent.
    assert store.read_pointer()['generation'] == 8


def test_journal_input_cache_and_task_env_dir_sync_all_safe_on_nt(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(fsutil, 'os', FakeOs('nt', _forbid_dir_open(calls)))

    journal = supervision.WorkerJournal(tmp_path / 'journal')
    try:
        journal.write(dict(phase='preparing'))
        journal.clear()
    finally:
        journal.close()

    cache = InputCache.__new__(InputCache)
    cache.root = tmp_path / 'input-cache'
    cache.root.mkdir()
    cache.index = cache.root / 'index.json'
    cache._save({})

    target = tmp_path / 'task-env.json'
    task_environments._atomic_json(target, {'ok': True})

    assert calls == [], f'directory os.open attempted on simulated Windows: {calls}'
    assert json.loads(cache.index.read_text()) == {}
    assert json.loads(target.read_text()) == {'ok': True}


def test_handler_store_startup_refuses_dir_not_writable_by_service_account(tmp_path):
    # POSIX mode 0o500 has NO group/other bits, so `_private_directory` passes it, yet an unprivileged
    # owner cannot create the pointer file. The effective write probe catches it at startup by name.
    if hasattr(os, 'geteuid') and os.geteuid() == 0:
        pytest.skip('root bypasses directory write mode bits')
    target = tmp_path / 'locked-store'
    target.mkdir(mode=0o700)
    os.chmod(str(target), 0o500)
    try:
        with pytest.raises(WorkloadError, match='handler_registry_directory_not_writable_by_service_account'):
            handler_installer.HandlerPackageStore(target, {}, {})
    finally:
        os.chmod(str(target), 0o700)
    assert not list(target.iterdir())


def test_handler_store_windows_private_dir_acl_helper_simulated(tmp_path, monkeypatch):
    # Simulate os.name == 'nt' inside handler_installer only via a module-local os proxy (pathlib untouched).
    class OsProxy:
        name = 'nt'

        def __getattr__(self, k):
            return getattr(os, k)

    monkeypatch.setattr(handler_installer, 'os', OsProxy())
    from livestack_node.workloads import windows_proc
    monkeypatch.setattr(windows_proc, 'current_user_sid', lambda: 'S-1-5-21-1-2-3-1001')
    # DACL with ONLY SYSTEM and Administrators ACEs passes `untrusted_rights` (all SIDs are in trusted set),
    # which is exactly the ACL trap from xc-win-1-native: `_private_directory` alone misses missing worker ACE.
    monkeypatch.setattr(windows_proc, 'untrusted_rights', lambda *a, **kw: None)
    d = tmp_path / 'nt-sim-store'
    d.mkdir()
    assert handler_installer._private_directory(d) is True
    # But with real effective write probe blocked (e.g. missing ACE for worker SID), startup refuses by name.
    assert handler_installer._writable_directory(d) is True
    monkeypatch.setattr(handler_installer, '_writable_directory', lambda _p: False)
    with pytest.raises(WorkloadError, match='not_writable_by_service_account'):
        handler_installer.HandlerPackageStore(d, {}, {})


def test_install_worker_ps1_sets_handler_releases_acl_for_service_account():
    text = (NODE_PY / 'deploy' / 'windows' / 'install-worker.ps1').read_text(encoding='utf-8')
    assert "Join-Path $state 'handler-releases'" in text
    assert "Lock $handlerReleases 'M'" in text
    assert 'icacls $handlerReleases /reset /t /c' in text


def test_changed_fs_modules_ast_python39_and_stdlib_only_import(tmp_path):
    paths = [NODE_PY / 'livestack_node' / 'workloads' / name for name in (
        'fsutil.py', 'handler_installer.py', 'input_cache.py', 'supervision.py', 'task_environments.py',
        'self_update.py', 'self_update_platform.py')]
    paths.append(NODE_PY / 'livestack_node' / 'engine_activation.py')
    for p in paths:
        ast.parse(p.read_text(encoding='utf-8'), filename=str(p), feature_version=(3, 9))

    script = """
import importlib.abc, sys
class Block(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in ('cryptography', 'pydantic', 'nacl'):
            raise ModuleNotFoundError('blocked', name=fullname)
sys.meta_path.insert(0, Block())
import livestack_node.workloads.fsutil
import livestack_node.workloads.handler_installer
import livestack_node.workloads.input_cache
import livestack_node.workloads.self_update
print('ok')
"""
    env = dict(os.environ, PYTHONPATH=str(NODE_PY))
    done = subprocess.run([sys.executable, '-B', '-c', script], cwd=str(tmp_path), env=env,
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
