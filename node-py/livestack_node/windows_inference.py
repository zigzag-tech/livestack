"""Native Windows inference preparation and supervised worker lifecycle.

Staging never grants fleet membership or qualification. Services can be installed
before a GPU arrives; status records software evidence separately from hardware.
"""
from __future__ import annotations

import argparse
import importlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4


def probe_runtime(modules=(), required_files=(), model_receipts=()):
    result = {'qualified': False, 'imports': {}, 'missing_files': [], 'models': {}, 'cuda': None}
    loaded = {}
    for name in dict.fromkeys(['torch', *modules]):
        try:
            module = importlib.import_module(name)
            loaded[name] = module
            result['imports'][name] = {'ok': True, 'version': str(getattr(module, '__version__', 'unknown'))}
        except Exception as error:
            result['imports'][name] = {'ok': False, 'error': f'{type(error).__name__}: {error}'[:1500]}
    result['missing_files'] = [str(p) for p in required_files if not Path(p).is_file()]
    for receipt in model_receipts:
        try:
            model = json.loads(Path(receipt).read_text(encoding='utf-8'))
            if model.get('state') != 'staged' or not model.get('files'):
                raise ValueError('model download is incomplete')
            snapshot = Path(model['snapshot'])
            for record in model['files']:
                path = snapshot/record['path']
                if not path.is_file() or path.stat().st_size != record['bytes']:
                    raise ValueError('model artifact is missing or has changed size: '+record['path'])
            result['models'][str(receipt)] = {'ok': True, 'revision': model['revision'], 'files': len(model['files'])}
        except Exception as error:
            result['models'][str(receipt)] = {'ok': False, 'error': f'{type(error).__name__}: {error}'[:1500]}
    torch = loaded.get('torch')
    if torch is not None:
        try:
            available = bool(torch.cuda.is_available())
            result['cuda'] = {'available': available, 'runtime': torch.version.cuda}
            if available:
                device = torch.cuda.get_device_properties(0)
                result['cuda'].update(name=device.name, total_bytes=device.total_memory,
                                      uuid=str(getattr(device, 'uuid', 'unknown')))
        except Exception as error:
            result['cuda'] = {'available': False, 'error': f'{type(error).__name__}: {error}'[:1500]}
    if (any(not value['ok'] for value in result['imports'].values()) or result['missing_files']
            or any(not value['ok'] for value in result['models'].values())):
        result['state'] = 'software-error'
    elif not (result['cuda'] or {}).get('available'):
        result['state'] = 'waiting-gpu'
    else:
        result['state'] = 'software-ready'
    return result


class InferenceProcess:
    """Create suspended, contain, then resume. Last job handle kills the tree."""
    def __init__(self, argv, cwd, env, *, name=None, memory_bytes=24*1024**3, cpu=4):
        from .workloads import windows_proc
        self.job = windows_proc.Job.create(name or 'Local\\livestack-inference-'+uuid4().hex,
                                          memory_bytes=memory_bytes, tasks=128, cpu=cpu)
        self.process = None
        try:
            self.process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                            creationflags=0x00000004 | 0x00000200 | 0x08000000)
            self.job.assign(self.process._handle)
            windows_proc.resume_process(self.process.pid)
        except BaseException:
            if self.process is not None:
                self.process.kill()
                self.process.wait(timeout=10)
            self.job.close()
            raise

    def close(self):
        if self.job is not None:
            self.job.terminate()
            self.job.close()
            self.job = None
        if self.process is not None:
            self.process.wait(timeout=15)
            if self.process.stdout:
                self.process.stdout.close()


class Supervisor:
    def __init__(self, config, stopping, *, probe=None):
        self.config, self.stopping = config, stopping
        self.root = Path(config['state_dir'])
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.status = {'state': 'starting', 'qualified': False}
        self.child = None
        self.probe = probe or self._probe

    def snapshot(self):
        with self.lock:
            return dict(self.status)

    def _publish(self, **status):
        with self.lock:
            self.status = {**status, 'qualified': False, 'updated_at': time.time(),
                           'launch_enabled': self.config.get('launch_enabled', False)}
            data = json.dumps(self.status, indent=2)
        temporary = self.root/'status.tmp'
        temporary.write_text(data, encoding='utf-8')
        temporary.replace(self.root/'status.json')

    def _environment(self):
        env = {**os.environ, **self.config.get('environment', {})}
        # Local qualification must precede any fleet activation. This supervisor
        # is deliberately a staging surface, not an alternate activation path.
        env.update(LIVESTACK_REGISTER='0', LIVESTACK_MESH_ENABLED='0', PYTHONUNBUFFERED='1')
        return env

    def _probe(self):
        child = InferenceProcess([self.config['argv'][0], '-m', 'livestack_node.windows_inference', '--probe',
                                  '--config', self.config['config_path']],
                                 self.config['cwd'], self._environment(),
                                 memory_bytes=self.config.get('memory_bytes', 24*1024**3),
                                 cpu=self.config.get('cpu', 4))
        deadline = time.monotonic()+180
        try:
            while not self.stopping.is_set():
                if time.monotonic() >= deadline:
                    raise TimeoutError('runtime probe exceeded 180 seconds')
                try:
                    output, _ = child.process.communicate(timeout=.1)
                    break
                except subprocess.TimeoutExpired:
                    continue
            else:
                return {'state': 'stopping', 'qualified': False}
            content = output.decode('utf-8', errors='replace')
            if child.process.returncode:
                raise RuntimeError('runtime probe failed: '+content[-1500:])
            return json.loads(content.strip().splitlines()[-1])
        finally:
            child.close()

    def _read_log(self, process):
        try:
            while True:
                line = process.stdout.readline(65536)
                if not line:
                    break
                logging.info('worker: %s', line.decode('utf-8', errors='replace').rstrip())
        except (OSError, ValueError):
            pass  # the service closes the pipe while stopping

    def run(self):
        try:
            while not self.stopping.is_set():
                if self.child is not None:
                    code = self.child.process.poll()
                    if code is None:
                        self.stopping.wait(1)
                        continue
                    self.child.close()
                    self.child = None
                    self._publish(state='worker-exited', exit_code=code)
                    # SCM recovery owns retries; never hide a crashing worker.
                    raise RuntimeError(f'inference worker exited ({code})')
                try:
                    report = self.probe()
                except Exception as error:
                    report = {'state': 'software-error', 'error': f'{type(error).__name__}: {error}'[:2000]}
                self._publish(**report)
                if report['state'] == 'software-ready':
                    if self.config.get('launch_enabled') is not True:
                        self._publish(**{**report, 'state': 'staged'})
                    else:
                        self.child = InferenceProcess(self.config['argv'], self.config['cwd'], self._environment(),
                                                      memory_bytes=self.config.get('memory_bytes', 24*1024**3),
                                                      cpu=self.config.get('cpu', 4))
                        threading.Thread(target=self._read_log, args=(self.child.process,), daemon=True).start()
                        self._publish(state='worker-running', pid=self.child.process.pid, preflight=report)
                self.stopping.wait(max(.01, float(self.config.get('interval_seconds', 60))))
        finally:
            if self.child is not None:
                self.child.close()
                self.child = None


def serve(config, stopping):
    supervisor = Supervisor(config, stopping)
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != '/health':
                self.send_error(404)
                return
            payload = json.dumps(supervisor.snapshot()).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', int(config['health_port'])), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        supervisor.run()
    finally:
        server.shutdown()
        server.server_close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    parser.add_argument('--probe', action='store_true')
    parser.add_argument('--console', action='store_true')
    parser.add_argument('--service-name', default='LivestackInference')
    args = parser.parse_args()
    config = json.loads(Path(args.config).read_text(encoding='utf-8-sig'))
    config['config_path'] = str(Path(args.config).resolve())
    if args.probe:
        print(json.dumps(probe_runtime(config.get('modules', []), config.get('required_files', []),
                                       config.get('model_receipts', []))))
        return
    Path(config['state_dir']).mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, handlers=[RotatingFileHandler(
        Path(config['state_dir'])/'service.log', maxBytes=8*1024**2, backupCount=2, encoding='utf-8')])
    if args.console:
        try:
            serve(config, threading.Event())
        except KeyboardInterrupt:
            pass
    else:
        from .workloads.windows_service import Service
        service = Service(args.service_name, args.config)
        service.target = lambda: serve(config, service.stop)
        service.dispatch()


if __name__ == '__main__':
    main()
