"""Persistent one-slot Linux/WSL, macOS or Windows worker, independent of submitting clients.

Handlers are installed argv vectors. Production workspaces must be a dedicated
bounded filesystem. Rootless Docker handlers use a private daemon with containers
parented inside the same delegated attempt cgroup.
"""
from __future__ import annotations

import json
import hashlib
import logging
import math
import os
from pathlib import Path
import re
import shutil
import sys
import threading
import time
import uuid
from urllib.error import HTTPError

from ..host_ledger import HostLedger
from ..hostview import HostView, cgroup_nonreclaimable
from .region_mirrors import region_environment
from .archive import relative_path, unpack
from . import docker_cache
from . import probed_labels
from . import causes
from . import log_excerpt
from . import dependency_cache
from .docker_runtime import RuntimeCleanupRefused, remove_data
from .client import WorkloadClient
from .doors import parse_object_relay
from . import cpu_admission as cpu_signals
from .cpu_admission import CpuAdmission
from .workspace_footprint import disputed_volume, review_stopped_workspace
from .resource_usage import sample as sample_resources, filesystem_used, unit_evidence, merge_evidence, CpuPeak
from .lease import LeaseKeeper, retry_transient, transient
from .model import ArtifactTooLarge, WorkloadError, encode, name
from .supervision import SystemdExecutor, WorkerJournal
if sys.platform == 'darwin':
    from . import darwin_proc
    from .darwin_supervision import LaunchdExecutor
if sys.platform == 'win32':
    from . import windows_proc
    from .windows_supervision import JobObjectExecutor
from .transfer import InputTransfer


def rmtree_writable(path):
    """rmtree that also removes read-only trees.

    Handlers unpack read-only source trees (files or whole directories at 0555);
    unlinking needs write permission on the PARENT directory, so a plain rmtree
    raises PermissionError on them. On 2026-09-29 that escaped reconcile() and
    wedged a worker for hours. Make every real directory owner-writable, retry.
    """
    try:
        shutil.rmtree(path)
        return
    except PermissionError:
        pass
    for base, dirs, files in os.walk(path):
        # Windows refuses to unlink a FILE with the read-only attribute
        # (mode 0444 there), whatever its directory allows.
        names = [*dirs, *files] if os.name == 'nt' else dirs
        for name in [base, *(os.path.join(base, d) for d in names)]:
            if not os.path.islink(name):
                try:
                    os.chmod(name, 0o700 | os.lstat(name).st_mode)
                except OSError:
                    pass
    shutil.rmtree(path)


def _tree_bytes(path):
    total = 0
    for base, _, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(base, name)).st_size
            except OSError:
                pass
    return total


MAX_TRANSFER_BYTES = 8 * 1024**3   # the authority's per-object bound
DEFAULT_TRANSFER_BYTES = 2 * 1024**3


def transfer_byte_limit(config):
    """Per-object upload and download ceiling (worker.json `transfer_max_bytes`).

    Defaults to 2 GiB. A worker that must move larger objects (an admitted
    docker-save image archive is ~3.6 GiB; benchday caps them at 8 GiB) sets it,
    up to the authority's 8 GiB object bound. Handler `output_max_bytes` still
    overrides the ceiling for that handler's result artifacts.
    """
    value = config.get('transfer_max_bytes', DEFAULT_TRANSFER_BYTES)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_TRANSFER_BYTES:
        raise WorkloadError('transfer_max_bytes must be an integer from 1 byte to 8 GiB')
    return value


def release_labels(livestack_pkg=None):
    """Labels naming the immutable release a worker runs from, read from `<release>/node-py/RELEASE.json`.

    Uses ordinary `labels` (never a new top-level report key) so even an authority from before
    self-update accepts the report. Returns {} for checkout-based workers with no RELEASE.json.
    """
    pkg = Path(livestack_pkg) if livestack_pkg is not None else Path(__file__).resolve().parent.parent
    release_json = pkg.parent / 'RELEASE.json'
    try:
        meta = json.loads(release_json.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    commit = meta.get('commit') if isinstance(meta, dict) else None
    if not isinstance(commit, str) or not re.fullmatch(r'[0-9a-f]{40}', commit):
        return {}
    name = release_json.parent.parent.name
    if not name or len(name) > 200:
        return {}
    return {'release': name, 'release_commit': commit[:12]}


# Stall-watchdog limits (stall_watchdog.py): how long the main thread may stay in a
# phase without announcing the next one. Each exceeds the longest bounded work the phase
# does (the download budget is 3600 s), so only a wedge reaches them. The result upload has
# no such bound, so `handoff` is renewed by every chunk the authority acknowledges.
STALL_STEP_SECONDS = 600
STALL_TRANSFER_SECONDS = 3600 + 300
STALL_MATERIALIZE_SECONDS = 1800
STALL_RUNNING_SECONDS = 300
STALL_HANDOFF_SECONDS = 1800


def _ledger_memory_claim(assignment, need):
    """The scheduler's admission-time memory claim, or `need` (the cgroup cap) when absent.

    Writing raw `need` here made the host broker charge full 10-16 GiB cgroup caps
    for e2e attempts using ~1-2 GiB, so `free ram_bytes` hit 0 while MemAvailable
    was tens of GiB and ASR model loads were refused.
    """
    claim = assignment.get('memory_claim')
    return int(claim) if claim is not None else int(need['memory_bytes'])


def offer_both_names(env):
    """Give every HARMONY_*/YAKGRID_* variable its other name too; a value already set is kept."""
    for key, value in list(env.items()):
        for prefix, other in (('HARMONY_', 'YAKGRID_'), ('YAKGRID_', 'HARMONY_')):
            if key.startswith(prefix):
                env.setdefault(other + key[len(prefix):], value)
    return env


class WorkloadWorker:
    # Match the authority's object bound without widening input/downloads.
    MAX_HANDLER_OUTPUT_BYTES = 8 * 1024**3

    def __init__(self, config):
        self.config = config
        self.probed_labels = probed_labels.ProbedLabels(config.get('label_tools'))
        self.watchdog = None  # set by worker_service.main; tests and one-shot callers run without
        self.client = WorkloadClient(config['authority'], config['token'], edge_key=config.get('edge_key'))
        self.local_artifacts = None
        if config.get('local_artifacts') is not None:
            from .local_artifacts import LocalArtifactStore
            local = config['local_artifacts']
            if not isinstance(local, dict) or set(local) - {'root', 'host', 'store', 'max_bytes', 'max_handles', 'ttl_seconds'}:
                raise WorkloadError('invalid local artifact worker configuration')
            if (self.client.capabilities().get('build_delivery') or {}).get('local_artifacts') != 1:
                raise WorkloadError('local_artifact_unsupported: authority capability is unavailable', 409)
            self.local_artifacts = LocalArtifactStore(local['root'], local['host'], local['store'],
                **{k: v for k, v in local.items() if k in ('max_bytes', 'max_handles', 'ttl_seconds')})
        self.journal = WorkerJournal(config['state_dir'])
        # macOS has no cgroups: launchd jobs plus wrapper-enforced limits
        # (openspec/changes/apple-host-compilation).
        self.darwin = sys.platform == 'darwin'
        # Windows: one Job Object per attempt (openspec/changes/windows-host-worker).
        self.windows = sys.platform == 'win32'
        if self.darwin:
            self.executor = LaunchdExecutor(config['worker'], state_dir=config.get('launchd_state_dir'))
        else:
            self.executor = (JobObjectExecutor if self.windows else SystemdExecutor)(config['worker'])
        self._cpu_load = (windows_proc.CpuLoad() if self.windows else darwin_proc.CpuLoad() if self.darwin else None)
        if self.darwin and config.get('host_pressure') is None and not config.get('remote_capacity_authoritative'):
            # The only memory reading a macOS worker has; without it absence of
            # a reading would look like absence of pressure.
            raise WorkloadError('a macOS worker requires a host_pressure reading')
        self.boot_issued = config.get('boot') is not None
        self.boot = name(config['boot'], 'worker boot') if self.boot_issued else uuid.uuid4().hex
        self.workspace = Path(config['workspace']).resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.base_handlers = config['handlers']
        self.handlers = dict(self.base_handlers)
        from .handler_installer import HandlerPackageStore
        self.handler_packages = HandlerPackageStore(config.get('handler_release_store',
            str(Path(config['state_dir'])/'handler-releases')), config.get('handler_runtimes', {}),
            self.base_handlers, platform_name=config.get('handler_platform'),
            architecture=config.get('handler_architecture'))
        self.handler_registry_failures = []
        # Releases the registry offered that this worker's platform cannot run: a named skip,
        # never a failure (openspec/changes/handler-platform-skip).
        self.handler_platform_skips = []
        self.handler_gc_receipts = []
        self.handler_registry_state = self.handler_packages.read_pointer()
        for handler_id, release_digest in self.handler_registry_state['defaults'].items():
            self.handlers[handler_id] = self.handler_packages.handler_config(release_digest, verify=False)
        self.handler_inventory = self.handler_packages.inventory(self.handler_registry_state['generation'],
            self.handler_registry_state['defaults'])
        self.task_environments = None
        self.task_environment_error = None
        self._environment_sweep_at = 0.0
        if config.get('task_environments') is not None:
            try:
                from .task_environments import TaskEnvironmentStore
                self.task_environments = TaskEnvironmentStore(config['task_environments'],
                    workspace=self.workspace, handlers=self.handlers)
            except Exception as error:
                self.task_environment_error = f'{type(error).__name__}: {str(error)[:512]}'
                logging.error('task_environment_support_disabled: %s', self.task_environment_error)
        if not self.handlers or any(h.get('backend', 'native') not in (
                'native', 'rootless-docker', 'rootless-docker-native') for h in self.handlers.values()):
            raise WorkloadError('worker requires installed native or rootless-docker handlers')
        transfer_timeout = config.get('transfer_timeout', self.client.timeout)
        if (isinstance(transfer_timeout, bool) or not isinstance(transfer_timeout, (int, float)) or
                not self.client.timeout <= transfer_timeout <= 3600):
            raise WorkloadError('transfer timeout must be between control timeout and one hour')
        # Bulk object PUT/GET may cross regions or wait for a configured mirror.
        # Keep that budget separate so control requests still fail fast.
        # `object_authority` (optional) is the same authority by another URL for object bulk:
        # with meshlink, a service exposed with --isolate, so bulk rides its own attachment and
        # cannot starve control traffic or the tunnel heartbeat (docs/transport-routes.md).
        transfer_client = WorkloadClient(config.get('object_authority') or config['authority'], config['token'],
                                         timeout=transfer_timeout, edge_key=config.get('edge_key'))
        doors = parse_object_relay(config.get('object_relay'))
        transfer_options = {} if not doors else dict(doors=[
            dict(name=d.name, client=WorkloadClient(d.url, config['token'], timeout=transfer_timeout,
                                                    edge_key=config.get('edge_key')),
                 key=d.key, parallel=d.parallel) for d in doors])
        # Blocks in flight on the direct authority route. A lossy long-RTT path caps one TCP stream
        # (node-c to the authority: 0.9 MB/s single, 4.6 MB/s over eight); default stays sequential.
        authority_parallel = config.get('authority_parallel', 1)
        if isinstance(authority_parallel, bool) or not isinstance(authority_parallel, int) or not 1 <= authority_parallel <= 8:
            raise WorkloadError('authority_parallel must be an integer 1..8')
        transfer_options['authority_parallel'] = authority_parallel
        limit = transfer_byte_limit(config)
        logging.info('object transfer ceiling is %d bytes', limit)
        self.transfer = InputTransfer(transfer_client, max_bytes=limit, **transfer_options)
        # Large compiler artifacts use their handler's output bound; input
        # downloads and framework logs keep the original transfer limit.
        self.output_transfers = {}
        for handler_name, handler in self.handlers.items():
            output_max_bytes = handler.get('output_max_bytes', self.transfer.max_bytes)
            if (isinstance(output_max_bytes, bool) or not isinstance(output_max_bytes, int) or
                    not 1 <= output_max_bytes <= self.MAX_HANDLER_OUTPUT_BYTES):
                raise WorkloadError('handler output_max_bytes must be an integer from 1 byte to 8 GiB')
            self.output_transfers[handler_name] = (
                self.transfer if output_max_bytes == self.transfer.max_bytes else
                InputTransfer(transfer_client, max_bytes=output_max_bytes, **transfer_options))
        self.output_mirror = None
        if config.get('output_mirror') is not None:
            from .artifact_mirror import InstalledArtifactMirror
            self.output_mirror = InstalledArtifactMirror(config['output_mirror'])
        mirror = None
        if config.get('input_mirror') is not None:
            from .input_mirror import InstalledInputMirror
            mirror = InstalledInputMirror(config['input_mirror'])
        self.input_cache = None
        if config.get('input_cache_bytes', 0):
            from .input_cache import InputCache
            cache_name = 'input-cache-'+hashlib.sha256(config['worker'].encode()).hexdigest()[:16]
            self.input_cache = InputCache(self.workspace/cache_name, self.transfer,
                max_bytes=config['input_cache_bytes'], max_entries=config.get('input_cache_entries', 32),
                retention_seconds=config.get('input_cache_retention_seconds', 14*86400), mirror=mirror,
                retained_seconds=config.get('input_cache_retained_seconds', 7*86400))
        self.store_guard = None
        if config.get('store_guard') is not None:
            from .store_guard import StoreGuard
            self.store_guard = StoreGuard(config['store_guard'], workspace=self.workspace, state_dir=config['state_dir'])
            self.store_guard.check_environment(config.get('environment'))
        self.reconciled = False
        self._host_pressure_state = None
        try:
            self.cpu_admission = CpuAdmission.validate(config.get('cpu_admission') or {})
        except ValueError as exc:
            raise WorkloadError(f'invalid cpu_admission: {exc}', 500) from None
        self._cpu_psi_state = None
        self._disk_state = None
        self._cpu_retrying, self._cpu_signal_checked = False, time.monotonic()
        self.cpu_signal = self._verify_cpu_signal()
        # The measured host every placement on it consults
        # (openspec/changes/host-memory-ledger). Model servers listed in
        # `host_services` are charged their learned host-RAM peak.
        # The shared host-RAM ledger (host_ledger.py): this worker's running
        # attempt is written there with its memory claim, so the host broker
        # does not grant a model load into RAM an attempt has been promised;
        # services the broker plans are read from it. Linux hosts only — the
        # Mac/Windows VM workers do not share their guest's RAM with a broker.
        self.host_ledger = (HostLedger(config.get('host_ledger_dir'))
                            if not (self.windows or self.darwin) else None)
        self._ledger_attempt = None  # (attempt id, claim bytes) while one runs
        self.host_view = HostView(services=config.get('host_services', []),
                                  peaks_path=Path(config['state_dir'])/'host-peaks-nonreclaimable.json',
                                  reserve_bytes=config.get('memory_reserve_bytes', 1024**3),
                                  ledger=self.host_ledger)
        # Workspaces that could not be removed: path -> last error text. They are
        # retried every step; a removal failure never blocks claiming/heartbeats.
        self.stuck_workspaces = {}
        self._logged_cleanup_failures = set()
        # Attempts whose unit is gone but whose Docker runtime dir could not be
        # removed: retried each step, never blocking claiming.
        self.stuck_runtimes = set()
        # Persistent Docker build cache (openspec/changes/docker-build-cache): disabled unless
        # worker.json `docker_cache` is valid, enabled and this is a Linux systemd worker.
        self.docker_cache, why = docker_cache.settings(config.get('docker_cache'))
        if self.docker_cache is not None and (self.darwin or self.windows):
            self.docker_cache, why = None, 'unsupported-platform'
        self.docker_cache_why = why
        if why.startswith('invalid') or why == 'unsupported-platform':
            logging.warning('docker_cache disabled: %s', why)
        if self.docker_cache is not None:
            cache_root = Path(self.docker_cache['path'])
            cache_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if cache_root.is_symlink() or cache_root.stat().st_uid != os.getuid() or cache_root.stat().st_mode & 0o077:
                logging.warning('docker_cache disabled: path is not a private directory of this user')
                self.docker_cache, self.docker_cache_why = None, 'invalid: path is not private'
            else:
                logging.info('docker_cache enabled: path=%s max_bytes=%d epoch=%d canary_every=%d',
                             cache_root, self.docker_cache['max_bytes'], self.docker_cache['epoch'],
                             self.docker_cache['canary_every'])

        # Persistent dependency cache (openspec/changes/dependency-cache): disabled unless
        # worker.json `dependency_cache` is valid and enabled on a Linux or macOS worker.
        self.dependency_cache, why = dependency_cache.settings(config.get('dependency_cache'))
        if self.dependency_cache is not None and self.windows:
            self.dependency_cache, why = None, 'unsupported-platform'
        if self.dependency_cache is not None and self.darwin:
            # launchd attempts have no sandbox that could hide the store (see _store_isolation).
            logging.warning('dependency_cache on macOS: the store is not hidden from attempts; only the digest '
                            'and audit_every guard against a same-uid writer')
        if why.startswith('invalid') or why == 'unsupported-platform':
            logging.warning('dependency_cache disabled: %s', why)
        if self.dependency_cache is not None:
            cache_root = Path(self.dependency_cache['path'])
            cache_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if cache_root.is_symlink() or cache_root.stat().st_uid != os.getuid() or cache_root.stat().st_mode & 0o077:
                logging.warning('dependency_cache disabled: path is not a private directory of this user')
                self.dependency_cache = None
            else:
                logging.info('dependency_cache enabled: path=%s max_bytes=%d epoch=%d refresh_every=%d',
                             cache_root, self.dependency_cache['max_bytes'], self.dependency_cache['epoch'],
                             self.dependency_cache['refresh_every'])

    def _stop(self, attempt):
        """executor.stop, except that a refused runtime-dir removal is not fatal.

        stop() raises RuntimeCleanupRefused only AFTER the unit and cgroup are
        verified gone (capacity is safe to release). One named log line per
        distinct (attempt, cause); retried by _retry_stuck_workspaces.
        """
        try:
            self.executor.stop(attempt)
            self.stuck_runtimes.discard(attempt)
        except RuntimeCleanupRefused as error:
            self.stuck_runtimes.add(attempt)
            key = ('runtime', attempt, str(error))
            if key not in self._logged_cleanup_failures:
                self._logged_cleanup_failures.add(key)
                logging.warning('docker runtime cleanup failed for attempt %s: %s (%d stuck runtimes)',
                                attempt, error, len(self.stuck_runtimes))

    def _record_docker_cache(self, completion, backend, output):
        """Put the attempt's cache outcome in its result; a cache fault never changes the verdict."""
        if backend not in ('rootless-docker', 'rootless-docker-native') or not isinstance(completion, dict):
            return
        try:
            outcome = docker_cache.read_outcome(output) or (
                dict(outcome='disabled', reason=self.docker_cache_why) if self.docker_cache is None else
                dict(outcome='unknown', reason='attempt wrote no cache record'))
            completion.setdefault('result', {})['docker_cache'] = outcome
            logging.info('attempt docker_cache: %s', json.dumps(outcome))
        except Exception as error:
            logging.warning('docker_cache outcome unavailable: %s: %s', type(error).__name__, error)

    @staticmethod
    def _record_metrics(completion, execution_seconds):
        """Report the worker-measured numbers under their metrics_schema names. A figure that
        was not measured is left out, never reported as 0."""
        if not isinstance(completion, dict) or not isinstance(completion.get('result'), dict):
            return
        metrics = {}
        if isinstance(execution_seconds, (int, float)) and not isinstance(execution_seconds, bool):
            metrics['attempt.execution_seconds'] = round(execution_seconds, 3)
        cache = completion['result'].get('docker_cache')
        if isinstance(cache, dict):
            for key in ('seconds', 'session_seconds'):
                if isinstance(cache.get(key), (int, float)) and not isinstance(cache.get(key), bool):
                    metrics['docker_cache.' + key] = cache[key]
        if metrics:
            completion['result']['metrics'] = metrics

    def _dependency_attempt(self, assignment, attempt, handler):
        """This attempt's dependency cache, or None (disabled, task environment, no handler argv, or a handler
        entry that has not opted in with `"dependency_cache": true`)."""
        if self.dependency_cache is None or assignment.get('environment') is not None or not handler.get('argv'):
            return None
        enrolled, why = dependency_cache.opted_in(handler)
        if not enrolled:
            if why.startswith('invalid'):
                logging.warning('dependency_cache not used for %s: %s', assignment['spec']['handler'], why)
            return None
        return dependency_cache.Attempt(self.dependency_cache, assignment['owner'], attempt, handler['argv'][0])

    def _store_isolation(self, dependency_attempt, backend):
        """Executor options that hide the dependency store from the attempt's sandbox.

        Not for the rootless-docker backends: an inaccessible path moves their unit to the system manager
        (sudo systemd-run), a different execution class than the one those handlers are admitted under.
        Not on macOS either: a launchd attempt has no mount namespace to hide a path in."""
        if dependency_attempt is None or self.darwin or backend in ('rootless-docker', 'rootless-docker-native'):
            return {}
        return {'inaccessible_paths': [self.dependency_cache['path']]}

    def _record_dependency_cache(self, completion, cache, source, output):
        """Store what the handler committed and report the outcome; never changes the verdict."""
        if cache is None or not isinstance(completion, dict):
            return
        try:
            if not cache.served and not cache.records:
                # Offered and never asked for is not an empty cache: it hid a renamed variable for a day (2026-12-31).
                cache.records = [dict(outcome='skipped', reason='not-requested')]
                logging.warning('dependency_cache: the handler opted in but never asked for its trees')
            if completion.get('outcome') != 'succeeded':
                # Only a finished, successful attempt may write the shared store: a failed or stopped one
                # may hold a half-built tree, and its commit file is not evidence of anything.
                outcome = cache.outcome([dict(path=entry[0], outcome='not-saved', reason='attempt-not-succeeded')
                                         for entry in cache.entries if entry[3] in ('miss', 'refresh', 'reused')])
            else:
                outcome = cache.outcome(cache.save(source, output))
            completion.setdefault('result', {})['dependency_cache'] = outcome
            logging.info('attempt dependency_cache: %s', json.dumps(outcome))
        except Exception as error:
            logging.warning('dependency_cache outcome unavailable: %s: %s', type(error).__name__, error)

    def _remove_workspace(self, path):
        """Remove an attempt workspace; on failure keep it for the next turn.

        Logs ONE named line per distinct (path, error), so a permanent failure
        cannot spam the rotating log; the line carries the running count/bytes.
        """
        path = Path(path)
        try:
            if path.exists():
                if self.store_guard is not None:
                    # Last look before the attempt's tree disappears: a model repo it wrote is a named violation.
                    self.store_guard.scan(root=path)
                remove_data(path)
                rmtree_writable(path)
            self.stuck_workspaces.pop(str(path), None)
            return True
        except Exception as error:
            text = '%s: %s' % (type(error).__name__, error)
            self.stuck_workspaces[str(path)] = text
            if (str(path), text) not in self._logged_cleanup_failures:
                self._logged_cleanup_failures.add((str(path), text))
                logging.warning('workspace cleanup failed: %s: %s (%d un-removable workspaces, %d bytes)',
                    path, text, len(self.stuck_workspaces),
                    sum(_tree_bytes(p) for p in self.stuck_workspaces))
            return False

    def _retry_stuck_workspaces(self):
        for attempt in list(self.stuck_runtimes):
            self._stop(attempt)
        for path in list(self.stuck_workspaces):
            self._remove_workspace(path)

    def _host_memory_limit(self):
        """Memory the HOST says it can spare, or None when no host is configured.

        A worker inside a VM sees only the guest's /proc/meminfo, which stays
        healthy while the host swaps: on 2026-09-28 a Lima guest reported ~15 GB
        available while a leaking emulator held 32 GB of its 36 GB macOS host, the
        guest missed lease renewals, and every attempt ended as an unexplained
        infrastructure failure. A host-side publisher writes
        {"ts": <epoch s>, "available_memory_bytes": <int>} to a file the guest can
        read; a missing, stale or malformed file reports 0, never "no limit" —
        absence of the reading must not look like absence of pressure.
        """
        spec = self.config.get('host_pressure')
        if spec is None:
            return None
        limit, state = 0, 'unreadable'
        try:
            reading = json.loads(Path(spec['path']).read_text())
            available, stamp = reading['available_memory_bytes'], reading['ts']
            if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (available, stamp)) or available < 0:
                state = 'malformed'
            elif time.time()-stamp > spec.get('max_age_seconds', 120):
                state = 'stale'
            else:
                limit, state = int(available), 'ok'
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if state != self._host_pressure_state:
            (logging.info if state == 'ok' else logging.warning)(
                'host pressure reading %s (reporting %d bytes available from it)', state, limit)
            self._host_pressure_state = state
        return limit

    def _disk(self, path):
        """(filesystem bytes, bytes free to this user)."""
        if self.windows:
            usage = shutil.disk_usage(path)
            return usage.total, usage.free
        stats = os.statvfs(path)
        return stats.f_blocks*stats.f_frsize, stats.f_bavail*stats.f_frsize

    def _cpu_stalled(self):
        """True when the host is genuinely stalled, or when it cannot be measured.

        PSI `full` is the share of time EVERY runnable task was waiting on a core
        (kernel >= 5.13), so it stays near zero on a merely busy host, unlike
        cpu_count - loadavg1, which is zero on any host with more runnable tasks than
        cores. An unreadable file reports stalled, never "no pressure".
        """
        stalled, state = True, 'unreadable'
        try:
            for line in Path(self.cpu_admission.psi_path).read_text().splitlines():
                fields = line.split()
                if fields and fields[0] == 'full':
                    avg60 = float(dict(f.split('=') for f in fields[1:])['avg60'])
                    stalled = avg60 > self.cpu_admission.stall_full_avg60_percent
                    state = 'stalled' if stalled else 'ok'
        except (OSError, ValueError, KeyError):
            pass
        if state != self._cpu_psi_state:
            (logging.info if state == 'ok' else logging.warning)('cpu pressure %s (psi)', state)
            self._cpu_psi_state = state
        return stalled

    def _verify_cpu_signal(self):
        """Startup positive control (openspec/changes/storage-headroom-admission): a bounded burn
        of cores+1 busy processes must move the chosen signal. Sets self._cpu_read (the signal in
        force) and returns the record the report carries. An inert psi_some/runqueue signal makes
        CPU unavailable; it never silently becomes another policy. Legacy `psi` is tested but
        stays advisory so an upgrade cannot withdraw a host's CPU."""
        policy, cfg = self.cpu_admission.policy, self.cpu_admission
        self._cpu_read, self._cpu_threshold, self._cpu_sampler = None, None, None
        if policy == 'loadavg' or self.windows or self.darwin:
            return dict(policy=policy, state='active', detail='no self-test for this policy')
        used, note = policy, ''
        if policy == 'psi_some':
            read = cpu_signals.psi_signal(cfg.psi_path, 'some', 'avg10')
            threshold = cfg.stall_some_avg10_percent
            try:
                read()
            except OSError:
                if cfg.fallback != 'runqueue':
                    return self._cpu_inert(policy, f'{cfg.psi_path} unreadable and no fallback configured')
                used, note = 'runqueue', f'psi_some unavailable ({cfg.psi_path} unreadable); using configured fallback runqueue. '
                logging.warning('cpu admission: %s', note.strip())
        elif policy == 'psi':
            read, threshold = cpu_signals.psi_signal(cfg.psi_path, 'full', 'avg10'), math.inf
        if used == 'runqueue':
            self._cpu_sampler = cpu_signals.RunqueueSampler(cfg.proc_root, cfg.window_seconds).start()
            read, threshold = self._cpu_sampler, cfg.stall_runnable_per_core
        result = cpu_signals.selftest(read, policy=used, threshold=threshold, cores=os.cpu_count() or 1,
                                      seconds=cfg.selftest_seconds)
        result = dict(policy=policy, state=result['state'], detail=(note + result['detail'])[:200])
        if result['state'] == 'inert' and policy == 'psi_some' and used == 'psi_some' and cfg.fallback == 'runqueue':
            # An inconclusive psi_some self-test (2026-10-12, node-f-release-2: avg10 read 30.69 before
            # and after the burn) must not leave the worker with no CPU: judge by the configured
            # runqueue fallback instead, and say so in cpu_signal.detail.
            logging.warning('cpu admission: %s; trying configured fallback runqueue', result['detail'])
            sampler = cpu_signals.RunqueueSampler(cfg.proc_root, cfg.window_seconds).start()
            second = cpu_signals.selftest(sampler, policy='runqueue', threshold=cfg.stall_runnable_per_core,
                                          cores=os.cpu_count() or 1, seconds=cfg.selftest_seconds)
            if second['state'] != 'inert':
                self._cpu_sampler = sampler
                self._cpu_read, self._cpu_threshold = sampler, cfg.stall_runnable_per_core
                return dict(policy=policy, state=second['state'],
                            detail=(f'psi_some inconclusive ({result["detail"][:60]}); using fallback runqueue: '
                                    + second['detail'])[:200])
            sampler.stop()
        if result['state'] == 'inert':
            logging.error('cpu admission: %s', result['detail'])
            if policy == 'psi':
                result['detail'] = ('signal_inert (legacy psi still gates on full avg60): ' + result['detail'])[:200]
                return result
            if self._cpu_sampler:
                self._cpu_sampler.stop()
            return result
        if policy != 'psi':
            self._cpu_read, self._cpu_threshold = read, threshold
        return result

    def _cpu_inert(self, policy, detail):
        logging.error('cpu admission: %s', detail)
        return dict(policy=policy, state='inert', detail=detail[:200])

    CPU_SIGNAL_RETRY_SECONDS = 120

    def _retry_inert_cpu_signal(self):
        """An inert self-test is a verdict about one moment (the baseline may have been busy or
        decaying), not about the host: re-run it in the background at most every
        CPU_SIGNAL_RETRY_SECONDS while inert, so a latched result cannot withhold CPU for hours."""
        now = time.monotonic()
        if (self.cpu_signal.get('state') != 'inert' or self._cpu_retrying
                or now - self._cpu_signal_checked < self.CPU_SIGNAL_RETRY_SECONDS):
            return
        self._cpu_retrying = True

        def run():
            try:
                result = self._verify_cpu_signal()
                self.cpu_signal = result
                logging.info('cpu admission re-check: %s %s', result['state'], result['detail'])
            except Exception:
                logging.exception('cpu admission re-check failed')
            finally:
                self._cpu_signal_checked = time.monotonic()
                self._cpu_retrying = False
        threading.Thread(target=run, daemon=True, name='cpu-signal-retry').start()

    def _available_cpu(self, capacity):
        if self.cpu_admission.policy in ('psi_some', 'runqueue') and not self.windows and not self.darwin:
            self._retry_inert_cpu_signal()
            # Verified-signal policies. Unverified inert or unreadable = no CPU, with the reason in the
            # report's cpu_signal; stalled likewise. Never a silent switch to loadavg.
            if self._cpu_read is None:
                return 0
            try:
                stalled = self._cpu_read() >= self._cpu_threshold
            except (OSError, ValueError, KeyError):
                stalled = True
            return 0 if stalled else max(0, capacity['cpu']-self.cpu_admission.reserve_cpu)
        if self.cpu_admission.policy == 'psi' and not self.windows and not self.darwin:
            if self._cpu_stalled():
                return 0
            return max(0, capacity['cpu']-self.cpu_admission.reserve_cpu)
        return max(0, min(capacity['cpu'], (os.cpu_count() or 1)-self._busy_cpus()))

    def _disk_unavailable(self, capacity, free):
        """Why offered disk is zero because of a reserve (None when it is not). Logged once per
        state change, not per report; announce-only: the operator owns the reserve."""
        reserve = self.config.get('disk_reserve_bytes', 1024**3)
        found = None
        if free-reserve <= 0 and capacity['disk_bytes'] > 0:
            found = dict(filesystem=str(self.workspace), free_bytes=int(free), reserve_bytes=int(reserve),
                         offered_bytes=0, capacity_bytes=int(capacity['disk_bytes']), reason='reserve_exceeds_free')
        else:
            for path in self.config.get('backing_filesystems', []):
                backing_free, backing_reserve = self._disk(path)[1], self.config.get('backing_reserve_bytes', 20*1024**3)
                if backing_free-backing_reserve <= 0 and capacity['disk_bytes'] > 0:
                    found = dict(filesystem=str(path), free_bytes=int(backing_free), reserve_bytes=int(backing_reserve),
                                 offered_bytes=0, capacity_bytes=int(capacity['disk_bytes']), reason='backing_reserve')
                    break
        state = None if found is None else (found['filesystem'], found['reason'])
        if state != self._disk_state:
            self._disk_state = state
            if found is None:
                logging.info('disk offer restored: free space is above the reserve')
            else:
                logging.warning('disk offer is 0: %s free %d < reserve %d (%s)', found['filesystem'],
                                found['free_bytes'], found['reserve_bytes'], found['reason'])
        return found

    def _busy_cpus(self):
        if self._cpu_load is None:
            return os.getloadavg()[0]
        busy = self._cpu_load.sample(os.cpu_count() or 1)
        # Unknown (first sample) is charged as a fully busy host, never as idle.
        return (os.cpu_count() or 1) if busy is None else busy

    # A claim outlives its last refresh by this long. Reports run every ~2 s idle
    # and ~10 s busy; a worker that dies stops refreshing and its claim lapses.
    LEDGER_TTL_S = 90.0

    def _ledger_refresh(self):
        if self.host_ledger is not None and self._ledger_attempt is not None:
            attempt, claim = self._ledger_attempt
            self.host_ledger.put('attempt', attempt, ttl_s=self.LEDGER_TTL_S,
                                 claim_bytes=claim, worker=self.config.get('worker'))

    def report(self):
        self._ledger_refresh()
        filesystem_bytes, filesystem_free = self._disk(self.workspace)
        if self.windows:
            # Not the Linux `host` block either: a WSL VM worker on the same
            # physical host reports its own guest view under the same `host`
            # principal, and placement subtracts every attempt's admission on
            # that host from both. Windows' available memory already counts the
            # VM (vmmem) as a consumer.
            memory = windows_proc.memory_status()
            host = dict(memory_total_bytes=memory['total'], memory_available_bytes=memory['available'],
                        memory_reserve_bytes=self.host_view.reserve_bytes)
        elif self.darwin:
            # Not the Linux `host` block: placement's measured-host path keys by
            # physical host, and a Lima VM worker on this Mac must not have its
            # claims charged against macOS memory. Available memory comes from
            # the host_pressure clamp below.
            total = darwin_proc.memory_total()
            host = dict(memory_total_bytes=total, memory_available_bytes=total,
                        memory_reserve_bytes=self.host_view.reserve_bytes)
        else:
            host = self.host_view.sample()
        # `capacity` is an operator ceiling, not the description of the host.
        # Absent, the worker offers the measured machine and placement decides
        # fit from measurement and claims.
        capacity = dict(self.config.get('capacity') or dict(
            cpu=os.cpu_count() or 1, memory_bytes=host['memory_total_bytes'], disk_bytes=filesystem_bytes))
        if self.config.get('require_dedicated_filesystem', True):
            if self.workspace.stat().st_dev == self.workspace.parent.stat().st_dev:
                raise WorkloadError('workspace is not a dedicated bounded filesystem', 503)
            if filesystem_bytes > self.config['workspace_bytes']:
                raise WorkloadError('workspace filesystem exceeds configured byte bound', 503)
        available = dict(capacity)
        available['memory_bytes'] = max(0, min(capacity['memory_bytes'],
            host['memory_available_bytes']-host['memory_reserve_bytes']))
        host_limit = self._host_memory_limit()
        if host_limit is not None:
            available['memory_bytes'] = min(available['memory_bytes'], host_limit)
            # Inside a VM the guest's MemAvailable is not the machine's.
            host['memory_available_bytes'] = min(host['memory_available_bytes'], host_limit)
        available['disk_bytes'] = max(0, min(capacity['disk_bytes'],
            filesystem_free-self.config.get('disk_reserve_bytes', 1024**3)))
        for path in self.config.get('backing_filesystems', []):
            headroom = self._disk(path)[1]-self.config.get('backing_reserve_bytes', 20*1024**3)
            available['disk_bytes'] = max(0, min(available['disk_bytes'], headroom))
        available['cpu'] = self._available_cpu(capacity)
        unavailable = self._disk_unavailable(capacity, filesystem_free)
        tags = probed_labels.merged(self.config.get('labels', {}), self.probed_labels.labels())
        for key, value in release_labels().items():
            if key in tags or len(tags) < 64:
                tags.setdefault(key, value)
        report = dict(capacity=capacity, available=available,
                      labels=tags,
                      handlers=list(self.handlers), ready=not self.config.get('observe_only', False))
        if getattr(self, 'local_artifacts', None) is not None:
            self.local_artifacts.sweep()
            report['local_artifacts'] = True
        if self.config.get('execution_limit') is not None:
            report['execution_limit'] = self.config['execution_limit']
        report['handler_inventory'] = self.handler_inventory
        if unavailable is not None:
            report['disk_unavailable'] = unavailable
        if self.cpu_signal['policy'] != 'loadavg':
            report['cpu_signal'] = self.cpu_signal
        report['handler_activation_failures'] = list(self.handler_registry_failures[-16:])
        if self.handler_platform_skips:
            # Only when non-empty: an authority from before handler-platform-skip refuses the
            # unknown key, and a worker with nothing to skip must keep reporting to it.
            report['handler_platform_skips'] = list(self.handler_platform_skips[-16:])
        report['handler_gc_receipts'] = list(self.handler_gc_receipts[-16:])
        if self.config.get('report_unit', False):
            # Default off: an authority from before declarative-worker-rollout refuses an unknown
            # report key, so a worker may report its deployment-unit parts only once the authority
            # that holds it understands them.
            from .unit import worker_unit_report
            unit_part = worker_unit_report(self.config.get('unit_verifier_dir'), self.handler_inventory)
            if unit_part is not None:
                report['unit'] = unit_part
        if self.config.get('report_device_fences', False):
            # Default off, like report_unit: an authority from before the rollout fence check refuses the key.
            # The host broker's exclusive device leases (a fenced_exclusive_run training job), so the rollout
            # planner sees the fence. Linux only: elsewhere no hostd unit is looked for and refusal is `unknown`.
            from .host_release import FENCE_URL, device_fences
            report['device_fences'] = device_fences(self.config.get('device_fences_url') or FENCE_URL, timeout=1)
        if self.task_environments is not None:
            profiles, replicas = self.task_environments.report()
            report['environment_profiles'] = profiles
            if replicas is not None:
                report['environment_replicas'] = replicas
        elif self.config.get('task_environments') is not None:
            # Explicit absence keeps ordinary handlers available while making
            # task environments ineligible for placement on this worker.
            report['environment_profiles'] = {}
        if not self.darwin and not self.windows:
            report['host'] = host
        return report

    def register(self, cleaned=()):
        pending_cleaned = list(cleaned)
        response = None
        for _ in range(3):
            response = self.client.request('worker/report',
                dict(boot=self.boot, report=self.report(), cleaned=pending_cleaned))
            pending_cleaned = []
            if not self._sync_handler_registry(response.get('handler_sync')):
                break
        else:
            logging.warning('handler_registry_sync_still_changing: using last accepted worker report')
        instructions = response.get('environment_cleanup', [])
        if not isinstance(instructions, list) or len(instructions) > 64:
            raise WorkloadError('authority returned invalid environment cleanup instructions', 502)
        if instructions and self.task_environments is None:
            raise WorkloadError('authority requested cleanup on a worker without task environment storage', 503)
        seen = set()
        for item in instructions:
            if (not isinstance(item, dict) or set(item) != {'handle', 'generation'} or
                    not isinstance(item['handle'], str) or not re.fullmatch(r'[a-f0-9]{32}', item['handle']) or
                    type(item['generation']) is not int or item['generation'] < 0 or item['handle'] in seen):
                raise WorkloadError('authority returned invalid environment cleanup identity', 502)
            seen.add(item['handle'])
            try:
                outcome = self.task_environments.remove_stale_replica(item['handle'], item['generation'])
            except Exception as error:
                logging.error('task_environment_stale_cleanup_failed: handle=%s generation=%s error=%s: %s',
                              item['handle'], item['generation'], type(error).__name__, str(error)[:512])
                continue
            logging.info('task_environment_stale_cleanup: handle=%s generation=%s outcome=%s',
                         item['handle'], item['generation'], outcome)
        return response

    def _sync_handler_registry(self, sync):
        if sync is None:
            return False
        if (not isinstance(sync, dict) or set(sync) != {
                'generation', 'defaults', 'releases', 'retention_seconds', 'references_complete'} or
                type(sync['generation']) is not int or sync['generation'] < 0 or
                not isinstance(sync['defaults'], dict) or len(sync['defaults']) > 64 or
                not isinstance(sync['releases'], list) or len(sync['releases']) > 256 or
                type(sync['references_complete']) is not bool or
                sync['retention_seconds'] is not None and type(sync['retention_seconds']) is not int):
            raise WorkloadError('authority returned invalid handler registry generation', 502)
        current = self.handler_packages.read_pointer(verify=False)
        defaults = dict(sync['defaults'])
        changed = False
        skipped = {}
        required = set(self.config.get('required_handler_releases', ()))
        mine = (self.handler_packages.platform, self.handler_packages.architecture)
        # Handlers that have a release for this platform in this sync: a foreign-platform release of one of them is a
        # sibling platform default, not a missing required release.
        served_here = {item.get('handler_id') for item in sync['releases'] if isinstance(item, dict) and
                       isinstance(item.get('manifest'), dict) and
                       (item['manifest'].get('platform'), item['manifest'].get('architecture')) == mine}
        for descriptor in sync['releases']:
            if (not isinstance(descriptor, dict) or set(descriptor) != {
                    'handler_id', 'release_digest', 'archive_digest', 'archive_bytes', 'manifest'}):
                raise WorkloadError('authority returned invalid handler release descriptor', 502)
            handler, digest = descriptor['handler_id'], descriptor['release_digest']
            if handler not in self.base_handlers:
                raise WorkloadError('authority selected a handler outside worker core policy', 403)
            manifest = descriptor['manifest']
            offered = (manifest.get('platform'), manifest.get('architecture')) if isinstance(manifest, dict) else (None, None)
            if offered != (self.handler_packages.platform, self.handler_packages.architecture):
                # The registry holds one default per handler id for the whole fleet. A release for
                # another platform is not this worker's to run: say so by name and do not download
                # it, unless the operator declared a release for this handler required here.
                reason = ('platform_not_supported: release %s/%s, worker %s/%s' % (
                    offered + (self.handler_packages.platform, self.handler_packages.architecture)))
                if handler in required and handler not in served_here:
                    reason = 'required_release_platform_missing: ' + reason
                    self._record_handler_registry_failure(sync['generation'], digest, reason)
                    logging.error('handler_release_activation_failed: generation=%s digest=%s reason=%s',
                                  sync['generation'], digest, reason)
                    return False
                skipped[digest] = dict(generation=sync['generation'], handler_id=handler, release_digest=digest,
                                       reason='platform_not_supported', release_platform=offered[0] or 'unknown',
                                       release_architecture=offered[1] or 'unknown')
                continue
            if digest not in {item['release_digest'] for item in self.handler_inventory['releases']}:
                temporary = self.handler_packages.root/('.handler-download-'+digest+'.tar')
                try:
                    self.transfer.get(descriptor['archive_digest'], temporary)
                    self.handler_packages.install(temporary, descriptor)
                except Exception as error:
                    reason = f'{type(error).__name__}: {str(error)[:120]}'
                    self._record_handler_registry_failure(sync['generation'], digest, reason)
                    logging.error('handler_release_activation_failed: generation=%s digest=%s reason=%s',
                                  sync['generation'], digest, reason)
                    return False
                finally:
                    temporary.unlink(missing_ok=True)
                changed = True
            try:
                self.handler_packages.handler_config(digest, verify=False)
            except Exception as error:
                reason = f'{type(error).__name__}: {str(error)[:120]}'
                self._record_handler_registry_failure(sync['generation'], digest, reason)
                logging.error('handler_release_activation_failed: generation=%s digest=%s reason=%s',
                              sync['generation'], digest, reason)
                return False
        for handler in list(defaults):
            if defaults[handler] in skipped:
                del defaults[handler]
        # Platform defaults (`<handler>@<platform>/<arch>`, openspec handler-platform-defaults): the one left after
        # the skips above is this worker's platform, and becomes its default for that handler. The keys themselves
        # never reach the pointer or the inventory, which name handler ids only.
        for key in [key for key in defaults if '@' in key]:
            digest = defaults.pop(key)
            defaults[key.split('@', 1)[0]] = digest
        self._record_handler_platform_skips(sync['generation'], skipped)
        if not changed and defaults == current['defaults']:
            if current['generation'] != sync['generation']:
                self.handler_packages.commit_pointer(sync['generation'], defaults)
                current = {'generation': sync['generation'], 'defaults': defaults}
            self.handler_registry_state = current
            pruned = self._prune_handler_packages(sync)
            if pruned:
                self.handler_inventory = self.handler_packages.inventory(sync['generation'], current['defaults'])
                return True
            self.handler_inventory = dict(self.handler_inventory, generation=sync['generation'])
            return False
        # Validate every selected package before replacing the durable pointer.
        installed_handlers = dict(self.handlers)
        for handler, digest in defaults.items():
            installed_handlers[handler] = self.handler_packages.handler_config(digest, verify=False)
        self.handler_packages.commit_pointer(sync['generation'], defaults)
        self.handler_registry_state = {'generation': sync['generation'], 'defaults': defaults}
        self.handlers = installed_handlers
        self.handler_inventory = self.handler_packages.inventory(sync['generation'], defaults)
        self.handler_registry_failures = [failure for failure in self.handler_registry_failures
            if failure['generation'] != sync['generation']]
        logging.info('handler_registry_activated: generation=%s releases=%d',
                     sync['generation'], len(sync['releases']))
        self._prune_handler_packages(sync)
        self.handler_inventory = self.handler_packages.inventory(sync['generation'])
        return True

    def _prune_handler_packages(self, sync):
        journal = self.journal.read()
        protected = set(sync['defaults'].values())
        if journal:
            identity = journal.get('assignment', {}).get('handler_release')
            if isinstance(identity, dict) and isinstance(identity.get('release_digest'), str):
                protected.add(identity['release_digest'])
        receipt = self.handler_packages.prune(
            {item['release_digest'] for item in sync['releases']}, protected,
            sync['retention_seconds'], generation=sync['generation'],
            references_complete=sync['references_complete'])
        previous = self.handler_gc_receipts[-1] if self.handler_gc_receipts else None
        if receipt != previous:
            self.handler_gc_receipts.append(receipt)
            self.handler_gc_receipts = self.handler_gc_receipts[-16:]
            if receipt['outcome'] == 'refused' or receipt.get('deleted'):
                logging.info('handler_release_gc: %s', json.dumps(receipt, sort_keys=True))
        if receipt.get('deleted'):
            return True
        return False

    def _record_handler_platform_skips(self, generation, skipped):
        # A standing fact about this worker for the current sync, not an event log.
        previous = {item['release_digest'] for item in self.handler_platform_skips}
        self.handler_platform_skips = list(skipped.values())[:16]
        for digest, item in skipped.items():
            if digest not in previous:
                logging.info('handler_release_platform_skipped: generation=%s handler=%s digest=%s release=%s/%s',
                             generation, item['handler_id'], digest, item['release_platform'],
                             item['release_architecture'])

    def _record_handler_registry_failure(self, generation, digest, reason):
        failure = {'generation': generation, 'release_digest': digest, 'reason': reason[:160]}
        self.handler_registry_failures = [item for item in self.handler_registry_failures
            if not (item['generation'] == generation and item['release_digest'] == digest)]
        self.handler_registry_failures.append(failure)
        self.handler_registry_failures = self.handler_registry_failures[-16:]

    def _handler_for_assignment(self, assignment, *, verify=True):
        release = assignment.get('handler_release')
        if release is None:
            return self.base_handlers[assignment['spec']['handler']]
        if release.get('handler_id') != assignment['spec']['handler']:
            raise WorkloadError('handler_assignment_identity_mismatch', 409)
        manifest = self.handler_packages.manifest(release['release_digest'], verify=verify)
        if any(release.get(field) != manifest[field] for field in (
                'handler_id', 'execution_contract', 'payload_schema', 'result_schema')):
            raise WorkloadError('handler_assignment_contract_mismatch', 409)
        return self.handler_packages.handler_config(release['release_digest'], verify=False)

    def reconcile(self):
        old = self.journal.read()
        if old:
            assignment = old['assignment']
            self._stop(assignment['attempt_id'])
            completion = old.get('completion')
            if completion is None and old.get('phase') == 'running':
                output = self.workspace/assignment['attempt_id']/'output'
                self._release_fleet_leases(output)
                result = self.executor.exit_result(output)
                if result is not None:
                    try:
                        completion = self._completion_from_exit(assignment, result)
                        completion = self._review_stopped_disk(assignment, completion, old.get('disk_scope'), old)
                        completion = self._attach_or_end_oversized(assignment, completion, output,
                                                                   assignment['attempt_id'], budget=0)
                    except (WorkloadError, HTTPError) as error:
                        # Cancellation or immutable-deadline expiry can fence the
                        # attempt before a restarted worker uploads its recovered
                        # receipt. The authority already owns the terminal state;
                        # abandon these obsolete artifacts so cleanup can finish.
                        if error.status != 409:
                            raise
                        completion = None
            if completion is None and self.boot_issued:
                # The session below cannot be replaced to fence a live assignment, so stop the
                # attempt and end it here; an already fenced one answers 409 and is only cleaned up.
                self._stop(assignment['attempt_id'])
                completion = self._bind_completion(assignment, dict(outcome='infrastructure', result=dict(
                    error='WorkerInterrupted', detail='execution was interrupted; its processes are stopped')))
            env = assignment.get('environment')
            if env and completion is not None and 'environment_receipt' not in completion:
                completion['environment_receipt'] = self._environment_receipt(assignment, None,
                    self.workspace/assignment['attempt_id']/'output', source_seconds=None,
                    cleanup_seconds=None, state='rebuild_required')
            if completion is not None:
                self.journal.write(dict(assignment=assignment, phase='completed', completion=completion))
            if completion:
                try:
                    acknowledgement = self.client.request('worker/complete', completion)
                except WorkloadError as error:
                    if error.status != 409:
                        raise
                    completion = None
                if completion and env and self.task_environments and \
                        completion.get('environment_receipt', {}).get('state') == 'parked':
                    if not self.task_environments.acknowledge_handle(env['handle'], env['generation'],
                                                                      acknowledgement.get('environment')):
                        logging.error('task_environment_restart_ack_missing: handle=%s generation=%s',
                                      env['handle'], env['generation'])
                elif completion and env and self.task_environments:
                    self.task_environments.invalidate(env['handle'])
            if env and completion is None and self.task_environments:
                self.task_environments.invalidate(env['handle'])
            # A restart or interrupted execution is a new worker session. This
            # fences any old live assignment before cleanup is acknowledged. An issued session
            # (a GitHub worker's signed credential names it) must be kept: the authority refuses
            # every other one, and a changed one wedged an iOS release for good (2026-12-30).
            if not self.boot_issued:
                self.boot = uuid.uuid4().hex
        response = self.register()
        cleaned = []
        # The authority may have committed an assignment whose poll response
        # never reached us. Deterministic unit identity makes that recoverable.
        for attempt in response['cleanup']:
            self._stop(attempt)
            path = self.workspace/attempt
            # The attempt is stopped; a workspace that resists removal is retried
            # each step, but must not keep the authority from readvertising us.
            self._remove_workspace(path)
            cleaned.append(attempt)
        if cleaned:
            response = self.register(cleaned)
        if not response['ready'] and not self.config.get('observe_only', False):
            raise WorkloadError('worker cleanup is incomplete', 503)
        if old:
            path = self.workspace/old['assignment']['attempt_id']
            self._remove_workspace(path)
        self.journal.clear()
        self.reconciled = True

    def _review_stopped_disk(self, assignment, completion, disk_scope, recovered=None):
        if not completion or completion.get('outcome') != 'infrastructure':
            return completion
        result = completion.get('result')
        docker = disk_scope in ('rootless-docker', 'rootless-docker-native')
        if disk_scope != 'native' and not docker:
            return completion
        if not disputed_volume(assignment, result, private_docker=docker):
            return completion
        handler = self._handler_for_assignment(assignment, verify=False)
        if handler.get('backend', 'native') != disk_scope:
            return completion
        reviewed = review_stopped_workspace(self.workspace, assignment, result, private_docker=docker,
                                            recovered=recovered)
        if docker and recovered is None:
            # remove_data precedes artifact upload. Preserve the stopped reading
            # across a crash, even when the walk refused a partial footprint.
            data = reviewed['resources']
            check = dict(attempt=assignment['attempt_id'], code=result['exit_code'],
                         volume=result['resources']['disk_delta_bytes'], review=data['disk_review'],
                         retained=data.get('workspace_footprint_bytes'))
            self.journal.write(dict(assignment=assignment, phase='running',
                                    disk_scope=disk_scope, disk_check=check))
        return self._completion_from_exit(assignment, reviewed)

    def _completion_from_exit(self, assignment, result):
        handler = self._handler_for_assignment(assignment, verify=False)
        code = result['exit_code']
        resources = result.get('resources', {})
        counters = (resources.get('oom_kill'), resources.get('pids_max_events')) if isinstance(resources, dict) else ()
        counters_valid = len(counters) == 2 and all(type(value) is int and value >= 0 for value in counters)
        resource_failure = counters_valid and any(value > 0 for value in counters)
        code_valid = type(code) is int
        need = assignment.get('spec', {}).get('need') if isinstance(assignment.get('spec'), dict) else None
        resource_breach = code_valid and code == 0 and causes.limit_breach(result, need) is not None
        success_evidence_missing = (code_valid and code == 0 and
                                    (not counters_valid or not isinstance(resources, dict) or
                                     resources.get('resource_evidence') == 'none'))
        success_valid = code_valid and code == 0 and causes.success_metadata(result, need=need) is not None
        infrastructure = (resource_failure or resource_breach or success_evidence_missing or not code_valid or
                          code in handler.get('infrastructure_exit_codes', []) or
                          (handler.get('backend') in ('rootless-docker', 'rootless-docker-native') and code == 75))
        outcome = 'succeeded' if success_valid and not resource_failure and not resource_breach else (
            'infrastructure' if infrastructure else 'product_failure')
        if not code_valid:
            result = dict(result, error='success_exit_code_invalid',
                          detail='exit receipt did not contain an integer exit code')
        elif success_evidence_missing:
            result = dict(result, error='success_resource_evidence_unavailable',
                          detail='OOM-kill and process-limit counters were not both available in the exit receipt')
        return dict(outcome=outcome, result=result)

    @staticmethod
    def _measured_phase(seconds, reason='measurement_unavailable'):
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds < 0 or not math.isfinite(seconds):
            return dict(seconds=None, reason=reason)
        return dict(seconds=float(seconds))

    def _environment_timings(self, assignment, output, *, transfer_seconds, source_seconds,
                             execution_seconds, cleanup_seconds):
        environment = assignment['environment']
        queue_seconds = environment.get('queue_seconds')
        timings = {
            'queue': self._measured_phase(queue_seconds, 'authority_queue_timing_unavailable'),
            'transfer': self._measured_phase(transfer_seconds, 'input_transfer_not_completed'),
            'source_materialization': self._measured_phase(source_seconds, 'source_materialization_not_started'),
            'dependencies': dict(seconds=None, reason='handler_uninstrumented'),
            'compile': dict(seconds=None, reason='handler_uninstrumented'),
            'test': dict(seconds=None, reason='handler_uninstrumented'),
            'execution': self._measured_phase(execution_seconds, 'handler_execution_not_started'),
            'cleanup': self._measured_phase(cleanup_seconds, 'cleanup_not_observed'),
        }
        trace = Path(output) / 'environment-timings.json'
        try:
            if not trace.is_file() or trace.is_symlink() or trace.stat().st_size > 2048:
                raise ValueError('timing trace missing or oversized')
            value = json.loads(trace.read_bytes())
            if not isinstance(value, dict):
                raise ValueError('timing trace fields are invalid')
            if value.get('version') == 1 and set(value) == {
                    'version', 'dependencies_seconds', 'compile_seconds', 'test_seconds'}:
                # Keep task-E2E handlers installed before the phase-reason
                # format upgrade readable during a rolling worker deployment.
                phases = {phase: {'seconds': value[phase + '_seconds']}
                          for phase in ('dependencies', 'compile', 'test')}
            elif value.get('version') == 2 and set(value) == {'version', 'phases'}:
                phases = value['phases']
                if not isinstance(phases, dict) or set(phases) != {'dependencies', 'compile', 'test'}:
                    raise ValueError('timing trace phases are invalid')
            else:
                raise ValueError('timing trace fields are invalid')
            for phase, measurement in phases.items():
                if not isinstance(measurement, dict) or set(measurement) not in ({'seconds'}, {'seconds', 'reason'}):
                    raise ValueError(f'{phase} timing fields are invalid')
                seconds = measurement['seconds']
                reason = measurement.get('reason')
                if seconds is None:
                    if not isinstance(reason, str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,63}', reason):
                        raise ValueError(f'{phase} unknown timing needs a reason')
                    timings[phase] = self._measured_phase(None, reason)
                elif (isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or
                        not 0 <= seconds <= 86400 or not math.isfinite(seconds) or reason is not None):
                    raise ValueError(f'{phase} timing is invalid')
                else:
                    timings[phase] = dict(seconds=float(seconds))
        except (OSError, ValueError, TypeError) as error:
            logging.info('task_environment_timing_unknown: job=%s reason=%s: %s',
                         assignment['job_id'], type(error).__name__, str(error)[:256])
        return timings

    def _environment_receipt(self, assignment, prepared, output, *, transfer_seconds=None, source_seconds,
                             execution_seconds=None, cleanup_seconds, state):
        if not assignment.get('environment'):
            return None
        timings = self._environment_timings(assignment, output,
            transfer_seconds=transfer_seconds, source_seconds=source_seconds,
            execution_seconds=execution_seconds, cleanup_seconds=cleanup_seconds)
        if prepared is not None and self.task_environments is not None:
            return self.task_environments.receipt(prepared, state=state, phase_timings=timings)
        environment = assignment['environment']
        compatibility = (self.task_environments.profile_digest(environment['profile'])
                         if self.task_environments else None) or environment.get('compatibility')
        if not isinstance(compatibility, str) or not re.fullmatch('[a-f0-9]{64}', compatibility):
            compatibility = hashlib.sha256(('unavailable:' + environment['profile']).encode()).hexdigest()
        return dict(version=1, handle=environment['handle'], generation=environment['generation'],
            profile=environment['profile'], compatibility=compatibility,
            source_digest=assignment['spec']['input_digest'], reuse_outcome='created',
            reason_code='worker_environment_unavailable',
            state='rebuild_required', bytes_used=0, phase_timings=timings, cache_components=[])

    def _close_lease(self, lease, attempt, in_flight):
        # A stuck renewal thread must never mask the error being propagated.
        try:
            lease.close()
        except Exception as error:
            logging.warning('lease close failed for %s: %s: %s', attempt, type(error).__name__, error)
            if in_flight is None:
                raise

    def _attach_or_end_oversized(self, assignment, completion, output, attempt, **retry):
        """Upload the result artifacts; an artifact over this worker's bound
        ends the attempt now as infrastructure, naming size and limit. No retry
        can shrink it, and failing here again on every step until the lease
        expires would abandon the attempt with no cause."""
        try:
            return retry_transient(lambda: self._attach_artifacts(assignment, completion, output),
                                   'attempt %s result upload' % attempt, **retry)
        except ArtifactTooLarge as error:
            logging.error('attempt %s ends: %s', attempt, error)
            ended = dict(completion, outcome='infrastructure',
                         result=dict(completion.get('result', {}), error='ArtifactTooLarge',
                                     detail=str(error)[:512], artifact_bytes=error.size,
                                     limit_bytes=error.limit))
            return retry_transient(lambda: self._attach_artifacts(assignment, ended, output),
                                   'attempt %s result upload' % attempt, **retry)

    def _attach_artifacts(self, assignment, completion, output):
        handler = self._handler_for_assignment(assignment, verify=False)
        artifacts = []
        declared = handler.get('outputs', []) if completion['outcome'] != 'infrastructure' else handler.get('infrastructure_outputs', [])
        for item in ['command.log', 'command.previous.log'] + declared:
            relative_path(item)
            path = Path(output)/item
            if not path.exists():
                continue
            if path.resolve() != path or not path.is_file():
                raise WorkloadError('artifact must be a private regular file')
            output_transfer = (self.output_transfers[assignment['spec']['handler']]
                              if item in declared else self.transfer)
            try:
                if path.stat().st_size > output_transfer.max_bytes:
                    raise ArtifactTooLarge(path.stat().st_size, output_transfer.max_bytes)
                if (getattr(self, 'local_artifacts', None) is not None and path.stat().st_size >= 1024**2 and
                        (assignment['spec'].get('delivery') or {}).get('consumer_host') == self.local_artifacts.host):
                    reference = self.local_artifacts.put(path, assignment)
                    bound = self.client.request('worker/local-artifacts', dict(boot=self.boot,
                        attempt_id=assignment['attempt_id'], fence=assignment['fence'], artifact=dict(name=item,
                        digest=reference['digest'], size=reference['size'], store=reference['store'],
                        handle=reference['handle'], ttl_seconds=self.local_artifacts.ttl_seconds)))
                    self.local_artifacts.bind(bound)
                    artifact = dict(digest=bound['digest'], size=bound['size'], local=bound)
                else:
                    # Each acknowledged chunk renews the handoff deadline: it bounds silence, not the
                    # size of the result over a slow link (2027-01-01: 2 GB at 1.4 MB/s needs 25 min).
                    artifact = output_transfer.put(path, assignment=assignment, progress=lambda: self._beat(
                        'handoff', STALL_HANDOFF_SECONDS))
            except ArtifactTooLarge as error:
                if completion['outcome'] != 'infrastructure':
                    raise
                # Evidence of a failure that is already being reported: do not
                # let its size turn the report itself into a failure.
                logging.warning('infrastructure output %s not shipped: %s', item, error)
                continue
            if self.output_mirror and 'local' not in artifact:
                try:
                    self.output_mirror.put(artifact['digest'], path, output_transfer.max_bytes)
                except WorkloadError as error:
                    # The authority CAS remains canonical and downstream
                    # workers retain their authenticated fallback path.
                    logging.warning('artifact mirror unavailable for %s: %s', artifact['digest'], error)
            artifacts.append(dict(name=item, **artifact))
        if completion['outcome'] == 'infrastructure':
            # Run logs are the evidence of why execution died; ship them even
            # when the handler declared no outputs. Best effort per file: a log
            # that cannot upload must never block the result handoff, and it
            # rides the canonical path only (diagnostics, not program inputs).
            shipped = {artifact['name'] for artifact in artifacts}
            logs = sorted(Path(output).glob('*.log')) + sorted(Path(output).parent.glob('*.log'))
            for path in logs[:16]:
                if path.name in shipped:
                    continue
                shipped.add(path.name)
                try:
                    artifact = self.transfer.put(path, assignment=assignment)
                except Exception as error:
                    logging.warning('infrastructure log %s not shipped: %s: %s',
                                    path.name, type(error).__name__, error)
                    continue
                artifacts.append(dict(name=path.name, **artifact))
        completion['result']['artifacts'] = artifacts
        if completion['outcome'] != 'succeeded':
            # The decisive command.log line rides the completion so the authority's typed cause can name
            # what broke (log_excerpt.py); None means the log was unreadable, and stays absent, not invented.
            found = log_excerpt.excerpt(Path(output)/'command.log', completion['result'].get('exit_code'))
            if found is not None:
                completion['result']['log_excerpt'] = found
        return self._bind_completion(assignment, completion)

    @staticmethod
    def _bind_completion(assignment, completion):
        """Name the exact attempt a completion is for."""
        completion.setdefault('result', {}).setdefault('artifacts', [])
        completion.update(boot=assignment['boot'], attempt_id=assignment['attempt_id'], fence=assignment['fence'],
                          input_digest=assignment['spec']['input_digest'])
        if assignment.get('handler_release') is not None:
            release = assignment['handler_release']
            completion['handler_result_identity'] = dict(job_id=assignment['job_id'],
                attempt_id=assignment['attempt_id'], fence=assignment['fence'],
                worker=assignment['worker'], boot=assignment['boot'],
                input_digest=assignment['spec']['input_digest'],
                handler_release={key: release[key] for key in (
                    'handler_id', 'release_digest', 'execution_contract', 'payload_schema', 'result_schema')})
        return completion

    def _beat(self, phase, limit):
        if self.watchdog is not None:
            self.watchdog.beat(phase, limit)

    def step(self):
        self._beat('step', STALL_STEP_SECONDS)
        if self.journal.read():
            self.reconciled = False
        if not self.reconciled:
            self.reconcile()
        self._retry_stuck_workspaces()
        if self.input_cache:
            self.input_cache.prune()
        if self.store_guard:
            self.store_guard.tick()
        if self.task_environments and time.monotonic() >= self._environment_sweep_at:
            try:
                self.task_environments.prune()
            except Exception as error:
                logging.error('task_environment_sweep_failed: %s: %s', type(error).__name__, str(error)[:512])
            self._environment_sweep_at = time.monotonic() + 60
        response = self.register()
        if response['cleanup']:
            self.reconciled = False
            self.reconcile()
        if not response['ready']:
            return False
        assignment = self.client.request('worker/claim', {'boot':self.boot})['assignment']
        if assignment is None:
            return False
        self._beat('execute', STALL_STEP_SECONDS)
        self.execute(assignment)
        return True

    def _execution_live_or_complete(self, attempt, output):
        if self.executor.exit_result(output) is not None:
            return True
        if self.executor.alive(attempt):
            return True
        # Close the exit race: the wrapper atomically publishes its receipt
        # immediately before systemd marks the unit inactive.
        return self.executor.exit_result(output) is not None

    def _attempt_env(self, assignment, root, output, objects, attempt, source_path=None,
                     environment_prepared=None):
        """The handler's environment. Ownership metadata travels with the job:
        YAKGRID_OWNER is the end user's owner string (labels.owner) when the
        submitter named one, else the submitting principal itself."""
        # Region package sources first (region_mirrors.py), the worker's own environment overrides them.
        env = region_environment(self.config)
        env.update(self.config.get('environment', {}))
        if self.store_guard is not None:
            env.update(self.store_guard.job_env())
        spec = assignment['spec']
        owner = (spec.get('labels') or {}).get('owner') or assignment['owner']
        env.update(HOME=str(root/'home'), TMPDIR=str(root/'tmp'),
                   YAKGRID_INPUT=str(source_path or root/'source'), YAKGRID_OUTPUT=str(output),
                   YAKGRID_INPUT_OBJECTS=str(objects),
                   YAKGRID_REQUEST=str(root/'request.json'), YAKGRID_ATTEMPT=attempt,
                   YAKGRID_OWNER=owner, YAKGRID_INPUT_DIGEST=spec['input_digest'])
        environment = assignment.get('environment')
        if environment is not None:
            env.update(YAKGRID_ENV_HANDLE=environment['handle'],
                       YAKGRID_ENV_GENERATION=str(environment['generation']),
                       YAKGRID_ENV_PROFILE=environment['profile'],
                       YAKGRID_PHASE_TIMINGS=str(output/'environment-timings.json'))
            if environment.get('purpose') == 'task_e2e':
                # Retained source is integrity-checked after the handler exits.
                # Python's default bytecode cache would create undeclared files
                # in that tree and make an otherwise passing attempt unparkable.
                env['PYTHONDONTWRITEBYTECODE'] = '1'
            components = [] if environment_prepared is None else [
                {key: component[key] for key in ('name', 'path', 'identity', 'outcome')}
                for component in environment_prepared['cache_components']]
            encoded_components = json.dumps(components, separators=(',', ':'))
            if len(encoded_components.encode()) > 16 * 1024:
                raise WorkloadError('task environment cache component handoff exceeds16KiB', 413)
            env['YAKGRID_ENV_CACHE_COMPONENTS'] = encoded_components
        if self.windows:
            # Windows tools read TEMP/TMP, not TMPDIR. The job's name lets a
            # handler find its attempt job (IsProcessInJob proves membership).
            env.update(TEMP=str(root/'tmp'), TMP=str(root/'tmp'), YAKGRID_JOB_OBJECT=self.executor.unit(attempt))
        compilation = assignment.get('compilation')
        if compilation is not None:
            if (type(self.config.get('compilation_launch_contract')) is not int or
                    self.config['compilation_launch_contract'] != 1 or
                    type(compilation.get('version')) is not int or compilation['version'] != 1):
                raise WorkloadError('compilation_launch_contract_unsupported', 403)
            env.update(YAKGRID_WORKER=assignment['worker'], YAKGRID_BOOT=assignment['boot'],
                       YAKGRID_JOB=assignment['job_id'], YAKGRID_FENCE=str(assignment['fence']),
                       YAKGRID_PHYSICAL_HOST=compilation['host'],
                       YAKGRID_POLICY_REVISION=compilation['policy_revision'])
        if spec.get('execution_provider') is not None:
            # The signed credential returned from the OIDC bootstrap is scoped
            # to one remote workflow and one queued YakGrid job. The compiler
            # guard revalidates the current attempt/fence through the authority
            # before each native compile launch.
            env.update(YAKGRID_EXECUTION_PROVIDER=spec['execution_provider'],
                       YAKGRID_AUTHORITY=self.config['authority'],
                       YAKGRID_REMOTE_TOKEN=self.config['token'])
        if self.config.get('fleet_url'):
            env['YAKGRID_FLEET_URL'] = self.config['fleet_url']
        if self.config.get('fleet_token'):
            env['YAKGRID_FLEET_TOKEN'] = self.config['fleet_token']
        # The Harmony -> YakGrid rename reaches handlers, host configs and workers at different
        # times. Until every installed handler reads YAKGRID_*, offer each variable under both names.
        return offer_both_names(env)

    def _executor_identity_options(self, assignment):
        # Called only after _attempt_env has validated any compilation grant.
        # macOS launchd and Windows Job Objects keep their native verifier paths.
        if isinstance(self.executor, SystemdExecutor):
            return {'host_identity_required': assignment.get('compilation') is not None}
        return {}

    def _release_fleet_leases(self, output, *, status=None, wall_s=None):
        """Release fleet residency leases the handler recorded in
        $YAKGRID_OUTPUT/leases.json, even after a crash. A dead fleet broker
        must not wedge attempt cleanup: leases expire by TTL, so failures are
        logged and swallowed. `status`/`wall_s` report how the workload went,
        when this process watched it run."""
        url = self.config.get('fleet_url')
        if not url:
            return
        from .lease_helper import release_leftovers
        try:
            released = release_leftovers(url, Path(output)/'leases.json',
                                         status=status, wall_s=wall_s)
        except Exception as error:
            logging.warning('fleet lease cleanup failed for %s: %s', output, error)
            return
        for lease_id in released:
            logging.info('released fleet lease %s from %s', lease_id, output)

    def execute(self, assignment):
        attempt = assignment['attempt_id']
        self.executor.unit(attempt)  # Validate before using identity as a path.
        root = self.workspace/attempt
        self.journal.write(dict(assignment=assignment, phase='preparing'))
        root.mkdir(exist_ok=False)
        lease = None
        completion = None
        started = None
        resource_sample = {}  # last good cgroup sample: the evidence if the wrapper dies before its receipt
        environment_prepared = None
        environment_view = None
        environment_isolation = {}
        source_materialization_started = None
        source_materialization_seconds = None
        transfer_seconds = 0.0
        execution_seconds = None
        cleanup_seconds = None
        output = root/'output'
        handler_backend = disk_scope = None
        dependency_attempt = None
        try:
            lease = LeaseKeeper(self.client, assignment, root/'lease',
                                interval=self.config.get('lease_interval', 10),
                                progress_path=output/'progress.json',
                                log_dirs=(output, output.parent)).start()
            spec = assignment['spec']
            self._beat('prepare', STALL_STEP_SECONDS)
            handler = self._handler_for_assignment(assignment)
            handler_backend = handler.get('backend')
            need = spec['need']
            if need.get('cpu', 0) <= 0 or need.get('memory_bytes', 0) < 64*1024**2:
                raise WorkloadError('native execution requires CPU and at least 64 MiB RAM')
            # Promised from here on at the scheduler's admission-time memory
            # claim (the cap only when no measured claim was assigned), so the
            # host broker reserves what placement reserved. Refreshed by every
            # report; dropped below.
            self._ledger_attempt = (attempt, _ledger_memory_claim(assignment, need))
            self._ledger_refresh()
            self._beat('transfer', STALL_TRANSFER_SECONDS)
            transfer_started = time.monotonic()
            bundle = (self.input_cache.get(assignment) if self.input_cache else
                      self.transfer.get(spec['input_digest'], root/'input.tar', assignment=assignment))
            transfer_seconds += time.monotonic() - transfer_started
            self._beat('materialize', STALL_MATERIALIZE_SECONDS)
            source_materialization_started = time.monotonic()
            unpack(bundle, root/'source', spec['input_digest'])
            if not self.input_cache:
                bundle.unlink()
            execution_source = root/'source'
            if assignment.get('environment') is not None:
                if self.task_environments is None:
                    raise WorkloadError('assigned task environment is unavailable on this worker', 503)
                environment_prepared = self.task_environments.prepare(assignment, root/'source',
                                                                       handler=spec['handler'])
                execution_source = environment_prepared['source']
                environment_view = self.task_environments.execution_view
                environment_isolation = dict(inaccessible_paths=[str(self.task_environments.root)],
                    bind_paths=[(str(execution_source), str(environment_view))])
                execution_cwd = environment_view
            else:
                execution_cwd = execution_source
            source_materialization_seconds = time.monotonic() - source_materialization_started
            objects = root/'input-objects'
            objects.mkdir()
            for item in spec.get('input_objects', []):
                destination = objects/item['name']
                self._beat('transfer', STALL_TRANSFER_SECONDS)
                transfer_started = time.monotonic()
                received = self.transfer.get(item['digest'], destination, assignment=assignment)
                transfer_seconds += time.monotonic() - transfer_started
                if received.stat().st_size != item['size']:
                    raise WorkloadError('input object size mismatch', 409)
            self._beat('materialize', STALL_MATERIALIZE_SECONDS)
            output.mkdir()
            (root/'request.json').write_text(encode(spec['payload']))
            env = self._attempt_env(assignment, root, output, objects, attempt, source_path=execution_cwd,
                                    environment_prepared=environment_prepared)
            for path in ('home', 'tmp'):
                (root/path).mkdir()
            dependency_attempt = self._dependency_attempt(assignment, attempt, handler)
            if dependency_attempt is not None:
                handshake = output/'dependency-cache'
                handshake.mkdir()
                env[dependency_cache.ENV_HANDSHAKE] = str(handshake)
                offer_both_names(env)  # set after _attempt_env, so it missed the copy made there
            if lease.lost.is_set():
                raise WorkloadError('execution lease lost during preparation', 409)
            # An updated configuration during recovery cannot establish that
            # dockerd wrote only to the attempt's own data root at launch.
            if handler.get('backend', 'native') == 'native':
                disk_scope = 'native'
            elif self.docker_cache is None and handler_backend in ('rootless-docker', 'rootless-docker-native'):
                disk_scope = handler_backend
            self.journal.write(dict(assignment=assignment, phase='running', disk_scope=disk_scope))
            started = time.monotonic()
            self.executor.start(attempt, handler['argv'], execution_cwd, output, env=env,
                cpu=need['cpu'], memory_bytes=need['memory_bytes'],
                max_seconds=handler.get('max_seconds', 3600), tasks=handler.get('max_tasks', 512), lease_file=root/'lease',
                rootless_docker=handler.get('backend') in ('rootless-docker', 'rootless-docker-native'),
                rootless_native=handler.get('backend') == 'rootless-docker-native',
                native_host_address=self.config.get('docker_native_host_address'),
                **({'docker_cache': docker_cache.plan(self.docker_cache, assignment['owner'], attempt)}
                   if self.docker_cache is not None and handler.get('backend') in ('rootless-docker', 'rootless-docker-native') else {}),
                **self._executor_identity_options(assignment),
                **(environment_isolation or self._store_isolation(dependency_attempt, handler_backend)))
            # Once execution starts, worker-process health alone cannot retain
            # the slot. A live supervised unit or its durable exit receipt must
            # prove that execution still exists or has reached result handoff.
            lease.require_liveness(lambda: self._execution_live_or_complete(attempt, output))
            last_report = time.monotonic()
            # The attempt's non-reclaimable high-water (anon+shmem+kernel), sampled
            # each turn. memory_peak_bytes counts page cache the kernel reclaims
            # freely, so placement learns claims from this figure instead
            # (openspec/changes/host-memory-ledger). A spike shorter than one
            # turn (~0.2 s) can be missed.
            if self.darwin or self.windows:
                attempt_cgroup = None
            else:
                control_group = self.executor.inspect(attempt).get('ControlGroup')
                attempt_cgroup = (Path('/sys/fs/cgroup')/control_group.lstrip('/')
                                  if control_group else None)
            nonreclaimable_peak = None
            cpu_window = CpuPeak()
            disk_baseline, disk_sampled = (filesystem_used(execution_cwd) if attempt_cgroup is not None else None), 0.0
            while True:
                self._beat('running', STALL_RUNNING_SECONDS)
                if lease.lost.is_set():
                    raise WorkloadError('execution lease lost', 409)
                if dependency_attempt is not None:
                    dependency_attempt.serve(handshake, execution_cwd)
                # On macOS the wrapper samples the tree's physical footprint
                # (already non-reclaimable) and reports its peak in the receipt.
                sample = (None if self.darwin else self.executor.memory_peak(attempt) if self.windows
                          else cgroup_nonreclaimable(attempt_cgroup))
                if sample is not None:
                    nonreclaimable_peak = max(nonreclaimable_peak or 0, sample)
                if attempt_cgroup is not None:
                    now = time.monotonic()
                    fresh = sample_resources(attempt_cgroup, execution_cwd if now-disk_sampled >= 5 else None,
                                             disk_baseline)
                    if now-disk_sampled >= 5:
                        disk_sampled = now
                    # Counters and high-water marks only grow; keep the largest seen.
                    for key, value in fresh.items():
                        resource_sample[key] = max(resource_sample.get(key, 0), value)
                    # Busiest-window cores (placement's cpu claim); absent until a full window ran.
                    if 'cpu_usage_usec' in fresh:
                        cpu_window.observe(now, fresh['cpu_usage_usec'])
                        if cpu_window.peak is not None:
                            resource_sample['cpu_peak_cores'] = round(cpu_window.peak, 3)
                result = self.executor.exit_result(output)
                if result is not None:
                    result = dict(result, resources=merge_evidence(
                        result.get('resources', {}), resource_sample, None))
                    if self.darwin:
                        nonreclaimable_peak = (result.get('resources') or {}).get('memory_peak_bytes')
                    if nonreclaimable_peak is not None:
                        result = dict(result, resources=dict(result.get('resources') or {},
                                      memory_nonreclaimable_peak_bytes=nonreclaimable_peak))
                    execution_seconds = time.monotonic() - started
                    result = dict(result, resources=dict(result['resources'], execution_seconds=round(execution_seconds, 3)))
                    completion = self._completion_from_exit(assignment, result)
                    break
                if time.monotonic()-last_report >= self.config.get('status_report_seconds', 10):
                    last_report = time.monotonic()
                    try:
                        self.register()
                    except Exception as error:
                        # A blip in reaching the authority must not kill a healthy
                        # attempt: the lease keeper owns the fence and stops us
                        # when the lease is really refused or expired.
                        if not transient(error):
                            raise
                        logging.warning('attempt %s: authority unreachable for status report (lease has %.0fs left): %s: %s',
                                        attempt, max(0, lease.deadline-time.monotonic()), type(error).__name__, error)
                state = self.executor.inspect(attempt)
                if state.get('ActiveState') in ('failed', 'inactive') or state.get('LoadState') == 'not-found':
                    # The wrapper can publish its receipt and exit between our
                    # first read and systemd inspection. Classify that receipt
                    # on the next iteration instead of retrying completed work.
                    if self.executor.exit_result(output) is not None:
                        continue
                    # No receipt: the cgroup is already gone (node-py/docs/measured-resources.md),
                    # so the unit's retained properties and the last loop sample are the evidence.
                    resources = merge_evidence(None, resource_sample, unit_evidence(state))
                    if resources.get('oom_kill') or resources.get('pids_max_events'):
                        completion = dict(outcome='infrastructure', result=dict(
                            error='WorkloadError', detail='execution stopped without a result', resources=resources))
                        execution_seconds = time.monotonic() - started
                        break
                    raise WorkloadError('execution stopped without a result', 503)
                time.sleep(.2)
        except Exception as error:
            if started is not None:
                execution_seconds = time.monotonic() - started
            detail = str(error)[:512] or type(error).__name__
            logging.warning('attempt %s stopped: %s: %s', attempt, type(error).__name__, detail)
            completion = dict(outcome='infrastructure', result={'error':type(error).__name__})
            completion['result']['detail'] = detail
            if started is not None:
                # Any stop after launch (including a lost lease) states what the attempt
                # measured; a limit kill must not be reported as only "lost".
                try:
                    unit = unit_evidence(self.executor.inspect(attempt))
                except Exception:
                    unit = {}
                completion['result']['resources'] = merge_evidence(None, resource_sample, unit)
        finally:
            # Never acknowledge completion or cleanup while owned work survives.
            self._beat('cleanup', STALL_HANDOFF_SECONDS)
            cleanup_started = time.monotonic()
            try:
                self._stop(attempt)
                # A heartbeat replacing the local deadline mid-walk would
                # invalidate the stopped directory's change-time evidence.
                if lease is not None:
                    lease.execution_stopped()
                # The cgroup is gone with the unit: its RAM is back in
                # MemAvailable, so the claim on the ledger ends here.
                self._ledger_attempt = None
                if self.host_ledger is not None:
                    self.host_ledger.drop('attempt', attempt)
                completion = self._review_stopped_disk(assignment, completion, disk_scope)
                self._record_docker_cache(completion, handler_backend, output)
                self._record_metrics(completion, execution_seconds)
                self._record_dependency_cache(completion, dependency_attempt, root/'source', output)
                remove_data(root)
                cleanup_seconds = time.monotonic() - cleanup_started
            except Exception:
                if lease:
                    self._close_lease(lease, attempt, sys.exc_info()[0])
                if environment_prepared and self.task_environments:
                    self.task_environments.release(environment_prepared)
                raise
            if assignment.get('environment') is not None:
                parked = completion['outcome'] in ('succeeded', 'product_failure') and attempt not in self.stuck_runtimes
                if parked and environment_prepared is not None:
                    try:
                        self.task_environments.verify_source(environment_prepared)
                    except Exception as error:
                        parked = False
                        completion['outcome'] = 'infrastructure'
                        completion['result']['environment_integrity_error'] = str(error)[:512]
                        logging.error('task_environment_source_integrity_failed: job=%s: %s: %s',
                                      assignment['job_id'], type(error).__name__, error)
                try:
                    environment_receipt = self._environment_receipt(assignment, environment_prepared, output,
                        transfer_seconds=transfer_seconds, source_seconds=source_materialization_seconds,
                        execution_seconds=execution_seconds, cleanup_seconds=cleanup_seconds,
                        state='parked' if parked else 'rebuild_required')
                except Exception as error:
                    parked = False
                    logging.error('task_environment_receipt_failed: job=%s: %s: %s',
                                  assignment['job_id'], type(error).__name__, str(error)[:512])
                    environment_receipt = self._environment_receipt(assignment, None, output,
                        transfer_seconds=transfer_seconds, source_seconds=source_materialization_seconds,
                        execution_seconds=execution_seconds, cleanup_seconds=cleanup_seconds,
                        state='rebuild_required')
                completion['environment_receipt'] = environment_receipt
                if environment_prepared is not None and self.task_environments is not None:
                    try:
                        self.task_environments.mark_awaiting_authority(environment_prepared,
                            state=environment_receipt['state'], bytes_used=environment_receipt['bytes_used'])
                    except Exception as error:
                        logging.error('task_environment_local_handoff_failed: handle=%s: %s: %s',
                                      environment_prepared['handle'], type(error).__name__, str(error)[:512])
                        self.task_environments.reject(environment_prepared)
                        environment_receipt.update(state='rebuild_required', bytes_used=0, cache_components=[])
        # The workload's wall time and verdict go back with the fleet leases it
        # held: the fleet broker joins them to the decision that placed it.
        self._release_fleet_leases(
            output,
            status=None if started is None else
            'ok' if completion['outcome'] == 'succeeded' else 'failed',
            wall_s=None if started is None else time.monotonic() - started)
        self._beat('handoff', STALL_HANDOFF_SECONDS)
        try:
            # The upload is idempotent by digest and the lease keeper is still
            # renewing: ride out a short authority outage instead of dropping
            # the finished result. Exhaustion raises with the cause named.
            handoff = dict(budget=self.config.get('handoff_retry_seconds', 60),
                           keep_going=lambda: lease is None or not lease.lost.is_set())
            completion = self._attach_or_end_oversized(assignment, completion, output, attempt, **handoff)
            self.journal.write(dict(assignment=assignment, phase='completed', completion=completion))
            if lease:
                lease.begin_handoff()
            acknowledged = retry_transient(lambda: self.client.request('worker/complete', completion),
                            'attempt %s completion' % attempt, **handoff)
            if environment_prepared is not None and self.task_environments is not None and \
                    completion.get('environment_receipt', {}).get('state') == 'parked':
                try:
                    if not self.task_environments.acknowledge(environment_prepared, acknowledged.get('environment')):
                        logging.error('task_environment_authority_ack_missing: handle=%s generation=%s',
                                      environment_prepared['handle'], environment_prepared['generation'])
                except Exception as error:
                    logging.error('task_environment_local_park_failed: handle=%s: %s: %s',
                                  environment_prepared['handle'], type(error).__name__, str(error)[:512])
        except (WorkloadError, HTTPError) as error:
            if error.status != 409:
                raise
            if environment_prepared is not None and self.task_environments is not None:
                self.task_environments.reject(environment_prepared)
            self.reconciled = False
        finally:
            if lease:
                self._close_lease(lease, attempt, sys.exc_info()[0])
            if environment_prepared is not None and self.task_environments is not None:
                self.task_environments.release(environment_prepared)
        # Keep evidence until authority acknowledgement; failed network writes
        # leave the journal and root for the next reconciliation pass.
        # A workspace that resists removal is retried by later steps; the finished
        # attempt is already acknowledged and must not turn into a wedge.
        self._remove_workspace(root)
        self.journal.clear()

    def close(self):
        self.journal.close()
