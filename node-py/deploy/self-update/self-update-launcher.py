#!/usr/bin/env python3
"""Stable entry point for worker self-update timers.

Copy this ONE file to a fixed path outside release directories (e.g.
`~/.local/libexec/livestack-self-update/self-update-launcher.py` or
`C:\\harmony\\self-update\\self-update-launcher.py`) and point the timer/unit/plist/task at it.
Release directories are immutable and pruned by retention; pointing a timer's PYTHONPATH at a
release dir would break the timer after that release is pruned. Instead the launcher finds the
release PYTHONPATH the worker service itself currently uses (unit Environment, plist
EnvironmentVariables, or service registry Environment), falling back to the newest release dir
that contains `self_update.py`, and runs `-m livestack_node.workloads.self_update` with `-B`.

Pure stdlib, Python 3.9+. Never logs or prints the worker token.
"""
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys


def _pythonpath_node_py(pythonpath, sep):
    for item in (pythonpath or '').split(sep):
        if item and item.replace('\\', '/').rstrip('/').endswith('/node-py'):
            return item, [p for p in pythonpath.split(sep) if p and p != item]
    return None, [p for p in (pythonpath or '').split(sep) if p]


def _newest_self_update_node_py(releases_dir):
    root = Path(releases_dir)
    if not root.is_dir():
        return None
    found = []
    for child in root.iterdir():
        if child.is_dir() and child.name.startswith('livestack-') and not child.is_symlink():
            pkg = child / 'node-py' / 'livestack_node'
            if (pkg / 'workloads' / 'self_update.py').is_file():
                found.append((child.stat().st_mtime, str(pkg.parent)))
    if not found:
        return None
    return sorted(found, reverse=True)[0][1]


def _linux_service_pythonpath(unit, unit_dir):
    proc = subprocess.run(['systemctl', '--user', 'show', unit, '-p', 'Environment'],
                          capture_output=True, timeout=20)
    text = proc.stdout.decode('utf-8', 'replace')
    matches = re.findall(r'(?:^|\s)"?PYTHONPATH=([^"\s]*)', text)
    if matches:
        return matches[-1]
    dropin_dir = Path(unit_dir).expanduser() / (unit + '.d')
    best = None
    for dropin in sorted(dropin_dir.glob('*.conf')):
        body = dropin.read_text(encoding='utf-8', errors='replace')
        for m in re.finditer(r'^Environment="?PYTHONPATH=([^"\n]*)"?$', body, re.M):
            best = m.group(1)
    return best or ''


def find_updater_pythonpath(cfg, system=None):
    """(pythonpath_entries_list, node_py_path) of a release containing self_update.py, or None."""
    su = cfg.get('self_update') or {}
    system = system or ('windows' if os.name == 'nt' else sys.platform)
    if system == 'darwin':
        plist_path = su.get('plist')
        if not plist_path and su.get('launchd_label'):
            plist_path = str(Path.home() / 'Library' / 'LaunchAgents' / (su['launchd_label'] + '.plist'))
        if plist_path and Path(plist_path).is_file():
            with open(plist_path, 'rb') as fh:
                data = plistlib.load(fh)
            node_py, others = _pythonpath_node_py(
                (data.get('EnvironmentVariables') or {}).get('PYTHONPATH', ''), ':')
            if node_py and (Path(node_py) / 'livestack_node' / 'workloads' / 'self_update.py').is_file():
                return [node_py] + others
    elif system == 'windows':
        import winreg
        service = su.get('service_name') or 'LivestackWorkloadWorker'
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                             'SYSTEM\\CurrentControlSet\\Services\\' + service, 0,
                             winreg.KEY_READ | winreg.KEY_WOW64_64KEY)
        try:
            entries, _t = winreg.QueryValueEx(key, 'Environment')
        finally:
            winreg.CloseKey(key)
        py = [e.split('=', 1)[1] for e in entries if e.upper().startswith('PYTHONPATH=')]
        node_py, others = _pythonpath_node_py(py[-1] if py else '', ';')
        if node_py and (Path(node_py) / 'livestack_node' / 'workloads' / 'self_update.py').is_file():
            return [node_py] + others
    else:
        unit = su.get('unit') or cfg.get('systemd_unit') or os.environ.get('LIVESTACK_WORKER_UNIT')
        if not unit:
            unit = 'livestack-workload-worker.service'
        elif not unit.endswith('.service'):
            unit += '.service'
        unit_dir = su.get('unit_dir') or '~/.config/systemd/user'
        py = _linux_service_pythonpath(unit, unit_dir)
        node_py, others = _pythonpath_node_py(py, ':')
        if node_py and (Path(node_py) / 'livestack_node' / 'workloads' / 'self_update.py').is_file():
            return [node_py] + others

    releases_dir = su.get('releases_dir')
    if not releases_dir:
        if system == 'windows':
            releases_dir = r'C:\harmony\releases'
        else:
            releases_dir = str(Path.home() / '.local' / 'share' / 'livestack-workload-releases')
    fallback = _newest_self_update_node_py(releases_dir)
    return [fallback] if fallback else None


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] != '--config' or len(argv) < 2:
        print('usage: self-update-launcher.py --config WORKER_CONFIG [--once|--check]', file=sys.stderr)
        return 2
    config_path = os.path.expanduser(argv[1])
    rest = argv[2:] or ['--once']
    with open(config_path, encoding='utf-8') as handle:
        cfg = json.load(handle)
    entries = find_updater_pythonpath(cfg)
    if not entries:
        print('self-update launcher: no installed release with livestack_node.workloads.self_update found',
              file=sys.stderr)
        return 1
    state_dir = cfg.get('state_dir') or str(Path(config_path).parent)
    os.makedirs(state_dir, exist_ok=True)
    env = dict(os.environ)
    env['PYTHONPATH'] = os.pathsep.join(entries)
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    proc = subprocess.run([sys.executable, '-B', '-m', 'livestack_node.workloads.self_update',
                           '--config', config_path] + rest, env=env, cwd=state_dir)
    return proc.returncode


if __name__ == '__main__':
    sys.exit(main())
