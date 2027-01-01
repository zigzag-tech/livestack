"""Native staging must not masquerade as qualified GPU inference."""
import importlib
import json
import os
from pathlib import Path
import subprocess
import socket
import sys
import threading
import time
from types import SimpleNamespace
import uuid
import urllib.request

import pytest


def test_windows_host_memory_without_psutil(monkeypatch):
    from livestack_node import meters
    from livestack_node.workloads import windows_proc
    monkeypatch.setitem(sys.modules, 'psutil', None)
    monkeypatch.setattr(sys, 'platform', 'win32')
    monkeypatch.setattr(windows_proc, 'memory_status', lambda: {'total': 32*1024**3, 'available': 8*1024**3})
    reading = meters._read_host_mem()
    assert reading['total_bytes'] == 32*1024**3
    assert reading['available_bytes'] == 8*1024**3


def test_missing_gpu_keeps_software_evidence(monkeypatch):
    from livestack_node.windows_inference import probe_runtime
    torch = SimpleNamespace(__version__='test', version=SimpleNamespace(cuda='test'),
                            cuda=SimpleNamespace(is_available=lambda: False))
    monkeypatch.setattr(importlib, 'import_module', lambda name: torch if name == 'torch' else SimpleNamespace())
    result = probe_runtime(['torch', 'qwen_asr'])
    assert result['state'] == 'waiting-gpu'
    assert result['imports']['qwen_asr']['ok']
    assert result['qualified'] is False


def test_broken_dependency_is_not_missing_gpu(monkeypatch):
    from livestack_node.windows_inference import probe_runtime
    def broken(name):
        raise ImportError('test dependency failure')
    monkeypatch.setattr(importlib, 'import_module', broken)
    result = probe_runtime(['qwen_asr'])
    assert result['state'] == 'software-error'
    assert result['imports']['qwen_asr']['ok'] is False
    assert result['qualified'] is False


def test_missing_model_is_not_reported_as_hardware_pending(monkeypatch, tmp_path):
    from livestack_node.windows_inference import probe_runtime
    torch = SimpleNamespace(__version__='test', version=SimpleNamespace(cuda='test'),
                            cuda=SimpleNamespace(is_available=lambda: False))
    monkeypatch.setattr(importlib, 'import_module', lambda name: torch)
    result = probe_runtime(required_files=[tmp_path/'missing.safetensors'])
    assert result['state'] == 'software-error'
    assert result['missing_files'] == [str(tmp_path/'missing.safetensors')]


def test_download_failure_receipt_does_not_count_as_staged_model(monkeypatch, tmp_path):
    from livestack_node.windows_inference import probe_runtime
    torch = SimpleNamespace(__version__='test', version=SimpleNamespace(cuda='test'),
                            cuda=SimpleNamespace(is_available=lambda: False))
    monkeypatch.setattr(importlib, 'import_module', lambda name: torch)
    receipt = tmp_path/'asr-receipt.json'
    receipt.write_text(json.dumps({'state': 'preparation-error', 'qualified': False}))
    assert probe_runtime(model_receipts=[receipt])['state'] == 'software-error'


def test_staging_forces_all_registration_off_even_if_inherited(tmp_path, monkeypatch):
    from livestack_node.windows_inference import Supervisor
    monkeypatch.setenv('LIVESTACK_REGISTER', '1')
    monkeypatch.setenv('LIVESTACK_MESH_ENABLED', '1')
    supervisor = Supervisor({'state_dir': str(tmp_path), 'environment': {
        'LIVESTACK_REGISTER': '1', 'LIVESTACK_MESH_ENABLED': '1'}}, threading.Event())
    environment = supervisor._environment()
    assert environment['LIVESTACK_REGISTER'] == '0'
    assert environment['LIVESTACK_MESH_ENABLED'] == '0'


def test_failed_windows_memory_measurement_remains_unknown(monkeypatch):
    from livestack_node import meters
    from livestack_node.workloads import windows_proc
    monkeypatch.setitem(sys.modules, 'psutil', None)
    monkeypatch.setattr(sys, 'platform', 'win32')
    monkeypatch.delattr(os, 'sysconf', raising=False)
    def unavailable():
        raise OSError('measurement unavailable')
    monkeypatch.setattr(windows_proc, 'memory_status', unavailable)
    reading = meters._read_host_mem()
    assert reading is None or ('total_bytes' not in reading and 'available_bytes' not in reading)


@pytest.mark.skipif(sys.platform != 'win32', reason='real Windows Job Objects')
def test_native_child_and_detached_descendant_die_on_close(tmp_path):
    from livestack_node.windows_inference import InferenceProcess
    from livestack_node.workloads import windows_proc
    script = tmp_path/'tree.py'
    script.write_text('''import subprocess, sys, time
subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], creationflags=8|512)
time.sleep(120)
''')
    child = InferenceProcess([sys.executable, str(script)], str(tmp_path), dict(os.environ),
                             name='inference-test-'+uuid.uuid4().hex,
                             memory_bytes=512*1024**2, cpu=1)
    try:
        deadline = time.monotonic()+15
        while time.monotonic() < deadline and len(child.job.pids()) < 2:
            time.sleep(.05)
        pids = child.job.pids()
        assert len(pids) >= 2
        assert child.job.limits()['kill_on_close']
    finally:
        child.close()
    deadline = time.monotonic()+5
    while any(windows_proc.pid_alive(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(.05)
    assert not any(windows_proc.pid_alive(pid) for pid in pids)


def test_preparation_does_not_launch_without_explicit_enable(tmp_path):
    from livestack_node.windows_inference import Supervisor
    stop = threading.Event()
    config = {'state_dir': str(tmp_path), 'argv': [sys.executable, '-c', 'raise SystemExit(99)'],
              'cwd': str(tmp_path), 'launch_enabled': False, 'interval_seconds': .01}
    supervisor = Supervisor(config, stop, probe=lambda: {'state': 'software-ready', 'qualified': False})
    thread = threading.Thread(target=supervisor.run)
    thread.start()
    try:
        deadline = time.monotonic()+2
        while time.monotonic() < deadline and supervisor.snapshot()['state'] != 'staged':
            time.sleep(.01)
        assert supervisor.snapshot()['state'] == 'staged'
        assert supervisor.child is None
        assert supervisor.snapshot()['qualified'] is False
    finally:
        stop.set()
        thread.join(3)
    assert not thread.is_alive()


@pytest.mark.skipif(sys.platform != 'win32', reason='real Windows Job Objects')
def test_stopping_during_import_probe_kills_probe_and_descendants(tmp_path):
    import livestack_node
    from livestack_node.windows_inference import Supervisor
    from livestack_node.workloads import windows_proc
    marker = tmp_path/'pids.json'
    (tmp_path/'slow_probe.py').write_text('''import json, os, pathlib, subprocess, sys, time
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
pathlib.Path(os.environ['PROBE_MARKER']).write_text(json.dumps([os.getpid(), child.pid]))
time.sleep(120)
''')
    config = {'state_dir': str(tmp_path/'state'), 'argv': [sys.executable],
              'cwd': str(tmp_path), 'modules': ['slow_probe'],
              'environment': {'PROBE_MARKER': str(marker),
                              'PYTHONPATH': str(tmp_path)+os.pathsep+str(Path(livestack_node.__file__).parents[1])}}
    path = tmp_path/'config.json'
    path.write_text(json.dumps(config))
    config['config_path'] = str(path)
    stop = threading.Event()
    supervisor = Supervisor(config, stop)
    thread = threading.Thread(target=supervisor.run, daemon=True)
    thread.start()
    pids = []
    try:
        deadline = time.monotonic()+15
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.05)
        assert marker.exists(), supervisor.snapshot()
        pids = json.loads(marker.read_text())
        stop.set()
        thread.join(5)
        assert not thread.is_alive(), 'runtime preflight ignored service stop'
        deadline = time.monotonic()+5
        while any(windows_proc.pid_alive(pid) for pid in pids) and time.monotonic() < deadline:
            time.sleep(.05)
        assert not any(windows_proc.pid_alive(pid) for pid in pids)
    finally:
        stop.set()
        for pid in pids:
            if windows_proc.pid_alive(pid):
                windows_proc.terminate_pid(pid)
        thread.join(5)


@pytest.mark.skipif(sys.platform != 'win32', reason='real Windows entrypoint and Job Objects')
def test_console_entrypoint_runs_the_real_preflight_module(tmp_path):
    import livestack_node
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    config = {'state_dir': str(tmp_path/'state'), 'argv': [sys.executable],
              'cwd': str(tmp_path), 'health_port': port, 'interval_seconds': .05,
              'launch_enabled': False, 'modules': ['missing_preflight_dependency_fixture']}
    path = tmp_path/'config.json'
    path.write_text(json.dumps(config))
    env = dict(os.environ, PYTHONPATH=str(Path(livestack_node.__file__).parents[1]))
    process = subprocess.Popen([sys.executable, '-m', 'livestack_node.windows_inference',
                                '--console', '--config', str(path)], env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic()+15
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=1) as response:
                    result = json.load(response)
                if result['state'] != 'starting':
                    break
            except OSError:
                pass
            time.sleep(.05)
        assert 'missing_preflight_dependency_fixture' in result.get('imports', {}), result
        assert result['state'] == 'software-error'
    finally:
        process.kill()
        process.wait(timeout=10)


@pytest.mark.skipif(sys.platform != 'win32', reason='real Windows Job Objects')
def test_worker_exit_fails_the_service_instead_of_silent_retries(tmp_path):
    from livestack_node.windows_inference import Supervisor
    supervisor = Supervisor({'state_dir': str(tmp_path),
                             'argv': [sys.executable, '-c', 'raise SystemExit(23)'],
                             'cwd': str(tmp_path), 'launch_enabled': True, 'interval_seconds': .01},
                            threading.Event(), probe=lambda: {'state': 'software-ready'})
    with pytest.raises(RuntimeError, match='worker exited.*23'):
        supervisor.run()
    assert supervisor.snapshot()['state'] == 'worker-exited'
    assert supervisor.snapshot()['exit_code'] == 23
    assert supervisor.snapshot()['qualified'] is False
    assert supervisor.child is None
