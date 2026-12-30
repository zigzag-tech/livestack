"""Durable workload authority. Every state transition is a SQLite transaction.

The database is the reservation ledger, not an advisory cache. Lease expiration
fences execution. A cleanup charge lasts until acknowledgement or prolonged
worker silence. The cleanup obligation itself lasts until acknowledgement.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import importlib.resources
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid

from . import causes, metrics_schema, resource_history, build_delivery
from .model import (Limits, failure_signature, WorkloadError, encode, host_view, identity, labels, name, resources,
                    RefusedAfterCommit, ScopeClosed, scope_key, scope_lease, submission)
from .environment_receipts import validate as validate_environment_receipt
from .decision_records import completion_record
from .model import (DEFAULT_BUCKET, activity as validate_activity, progress as validate_progress,
                    progress_policy as validate_progress_policy)

TERMINAL = ("succeeded", "failed", "cancelled", "expired")


DISK_REASONS = ("reserve_exceeds_free", "backing_reserve")
CPU_STATES = ("active", "active_unverified", "inert")


def validate_disk_unavailable(value):
    """Fixed keys, non-negative integers: the worker's own account of why it offers no disk."""
    keys = {"filesystem", "free_bytes", "reserve_bytes", "offered_bytes", "capacity_bytes", "reason"}
    if (not isinstance(value, dict) or set(value) != keys or not isinstance(value["filesystem"], str)
            or len(value["filesystem"]) > 256 or value["reason"] not in DISK_REASONS
            or any(type(value[k]) is not int or value[k] < 0 for k in keys - {"filesystem", "reason"})):
        raise WorkloadError("invalid disk_unavailable report")
    return value


def validate_cpu_signal(value):
    if (not isinstance(value, dict) or set(value) - {"policy", "state", "detail", "selftest"}
            or {"policy", "state"} - set(value) or value["state"] not in CPU_STATES
            or not isinstance(value["policy"], str) or len(value["policy"]) > 32
            or any(not isinstance(value.get(k, ""), str) or len(value.get(k, "")) > 200 for k in ("detail", "selftest"))):
        raise WorkloadError("invalid cpu_signal report")
    return value


def validate_device_fences(value):
    """A worker's read of its host's exclusive device fences (host_release.device_fences). Closed and bounded."""
    lease_keys = {"device_id", "owner", "state"}
    if (not isinstance(value, dict) or set(value) - {"state", "leases", "reason"} or "state" not in value
            or value["state"] not in ("clear", "fenced", "no_broker", "unknown")
            or not isinstance(value.get("leases", []), list) or len(value.get("leases", [])) > 16
            or not isinstance(value.get("reason", ""), str) or len(value.get("reason", "")) > 200
            or any(not isinstance(lease, dict) or set(lease) != lease_keys
                   or any(not isinstance(lease[k], str) or not 0 < len(lease[k]) <= 128 for k in lease_keys)
                   for lease in value.get("leases", []))
            or (value["state"] == "fenced") != bool(value.get("leases"))):
        raise WorkloadError("invalid device_fences report")
    return value


def _limit_breach(result, need):
    """Shared resource-limit classifier used by storage and worker completion."""
    return causes.limit_breach(result, need)


class WorkloadStore:
    @staticmethod
    def parse_environment_handlers(environment_handlers, handlers):
        installed = set(handlers)
        parsed = {}
        for handler, policy in dict(environment_handlers or {}).items():
            if handler not in installed or not isinstance(policy, dict) or \
                    set(policy) - {'purpose', 'profile', 'check_ids', 'payload_modes'}:
                raise ValueError('invalid environment handler policy')
            purpose, profile = policy.get('purpose'), policy.get('profile')
            if purpose not in ('development', 'task_e2e', 'full_e2e', 'publishing', 'release'):
                raise ValueError(f'invalid environment purpose for {handler}')
            try:
                name(profile, 'environment profile')
            except WorkloadError as error:
                raise ValueError(f'invalid environment profile for {handler}') from error
            checks = policy.get('check_ids')
            modes = policy.get('payload_modes', [])
            if ((checks is not None and (not isinstance(checks, list) or not checks or len(checks) > 256 or
                    any(not isinstance(item, str) or not item or len(item) > 160 for item in checks) or
                    len(set(checks)) != len(checks))) or
                    not isinstance(modes, list) or len(modes) > 32 or
                    any(not isinstance(item, str) or not item or len(item) > 64 for item in modes) or
                    len(set(modes)) != len(modes) or (modes and purpose != 'development')):
                raise ValueError(f'invalid task check policy for {handler}')
            parsed[handler] = dict(purpose=purpose, profile=profile,
                check_ids=tuple(checks) if checks is not None else None, payload_modes=tuple(modes))
        return parsed

    def __init__(self, path, *, handlers, limits=None, clock=time.time, compilation_policy=None,
                 execution_providers=None, remote_hosts=None, environment_handlers=None,
                 decision_ledger=None, decision_emitter_id='workload-authority', progress_policy=None):
        self.path = str(path)
        self.progress_policy = validate_progress_policy(progress_policy)
        self.handlers = set(handlers)
        self.limits = limits or Limits()
        self.clock = clock
        self.compilation_policy = compilation_policy
        # worker id -> the policy refusal of its LAST worker/report (cleared by the next accepted one), so the
        # roster says "refused by policy" instead of "silent". Keyed by the authenticated worker principal, so
        # it is bounded by the configured worker count; in memory because a refused worker re-reports within
        # its retry interval of an authority restart.
        self.policy_refusals = {}
        self.execution_providers = dict(execution_providers or {})
        self.remote_hosts = dict(remote_hosts or {})
        self.environment_handlers = self.parse_environment_handlers(environment_handlers, self.handlers)
        self.decision_ledger = decision_ledger
        self.decision_emitter_id = decision_emitter_id
        self._decision_ledger_lock = threading.Lock()
        self._decision_ledger_failure = None
        if (set(self.execution_providers) - self.handlers or
                any(not isinstance(p, str) or not p for p in self.execution_providers.values())):
            raise ValueError('invalid configured remote handler mapping')
        # Principals are bound by the HTTP server (service.py / WorkloadServer).
        # A standalone store has no caps and behaves exactly as before binding.
        self.principals = {}
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA journal_size_limit=16777216")
            # importlib.resources, not Path(__file__): the package also runs from a zip (benchday runtime.zip).
            db.executescript(importlib.resources.files(__package__).joinpath("schema.sql").read_text())
            # Additive migrations for databases created before these columns.
            if "labels" not in {row[1] for row in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("ALTER TABLE jobs ADD COLUMN labels TEXT NOT NULL DEFAULT '{}'")
            if "progress" not in {row[1] for row in db.execute("PRAGMA table_info(attempts)")}:
                db.execute("ALTER TABLE attempts ADD COLUMN progress TEXT")
            if "compilation" not in {row[1] for row in db.execute("PRAGMA table_info(attempts)")}:
                db.execute("ALTER TABLE attempts ADD COLUMN compilation TEXT")
            if "environment_handle" not in {row[1] for row in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("ALTER TABLE jobs ADD COLUMN environment_handle TEXT")
            if "environment_generation" not in {row[1] for row in db.execute("PRAGMA table_info(attempts)")}:
                db.execute("ALTER TABLE attempts ADD COLUMN environment_generation INTEGER")
            if "handler_release" not in {row[1] for row in db.execute("PRAGMA table_info(attempts)")}:
                db.execute("ALTER TABLE attempts ADD COLUMN handler_release TEXT")
            if "decision_id" not in {row[1] for row in db.execute("PRAGMA table_info(attempts)")}:
                db.execute("ALTER TABLE attempts ADD COLUMN decision_id TEXT")
            if "scope" not in {row[1] for row in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("ALTER TABLE jobs ADD COLUMN scope TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS jobs_scope ON jobs(owner,scope,state)")
            for table, column, declaration in (("jobs", "cause", "TEXT"), ("jobs", "placement", "TEXT"),
                                               ("attempts", "progress_changed", "REAL"),
                                               ("attempts", "progress_reported", "REAL"),
                                               ("attempts", "phase_started", "REAL"),
                                               ("attempts", "activity_at", "REAL"),
                                               ("attempts", "progress_pending", "TEXT"),
                                               ("attempts", "progress_dropped", "INTEGER"),
                                               ("attempts", "bucket_tokens", "REAL"),
                                               ("attempts", "bucket_at", "REAL"),
                                               ("attempts", "memory_claim", "INTEGER")):
                if column not in {row[1] for row in db.execute(f"PRAGMA table_info({table})")}:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
            db.execute("CREATE INDEX IF NOT EXISTS jobs_environment ON jobs(environment_handle,state)")
            from .provenance import migrate
            migrate(db)
            environment_columns = {row[1] for row in db.execute("PRAGMA table_info(task_environments)")}
            for column, declaration in (('writer_job', 'TEXT'), ('writer_attempt', 'TEXT'),
                                        ('affinity_started', 'REAL')):
                if column not in environment_columns:
                    db.execute(f'ALTER TABLE task_environments ADD COLUMN {column} {declaration}')
        # Derived data: filled once from the last attempts when the table is empty.
        self.metrics_stats = dict(undeclared_total=0, misscoped_total=0, recent_dropped=[])  # since process start
        self.resource_floor = None
        self.resource_floor_unavailable = None
        self.resource_history_max_age = resource_history.MAX_AGE_SECONDS
        self.resource_backfilled = None
        try:
            with self.transaction() as db:
                self.resource_backfilled = resource_history.backfill(db, self.clock())
        except sqlite3.Error:
            pass  # stated as `history_backfill: failed` in status; the table is derived data

    def bind_principals(self, principals):
        """The caller-principal table, for per-principal caps and the job list."""
        self.principals = {p.id: p for p in principals}

    def record_decision(self, record):
        if self.decision_ledger is None:
            return False
        try:
            written = self.decision_ledger.append(record)
        except Exception:
            written = None
        if written is None:
            with self._decision_ledger_lock:
                self._decision_ledger_failure = 'write_failed'
            return False
        return True

    def _declared_metrics(self, result, release):
        """Keep only metrics that have a definition (worker schema or the handler release
        manifest). Dropped names are counted and a few shown in status, so a typo is visible."""
        if not isinstance(result, dict) or 'metrics' not in result:
            return result
        declared = ()
        registry = getattr(self, 'handler_registry', None)
        if release is not None and registry is not None and isinstance(result['metrics'], dict):
            try:
                declared = registry.release_descriptor(release['release_digest'])['manifest'].get('metrics', ())
            except WorkloadError:
                declared = ()  # unreadable manifest: only worker-defined metrics survive
        accepted, undeclared, misscoped = metrics_schema.filter_metrics(
            result['metrics'] if isinstance(result['metrics'], dict) else {}, declared)
        stats = self.metrics_stats
        stats['undeclared_total'] += len(undeclared) + (0 if isinstance(result['metrics'], dict) else 1)
        stats['misscoped_total'] += len(misscoped)
        stats['recent_dropped'] = (stats['recent_dropped'] + undeclared + misscoped)[-metrics_schema.MAX_UNDECLARED_SHOWN:]
        return dict(result, metrics=accepted)

    def set_resource_floor(self, floor):
        """Install (or, with None, remove) the validated `resource_floor` section. Called at
        startup and on every SIGHUP; config.ResourceFloor owns the rules."""
        if floor is None:
            self.resource_floor, self.resource_history_max_age = None, resource_history.MAX_AGE_SECONDS
            return
        floor = dict(dict(margin=1.15, min_samples=5, dimensions=['memory_bytes'], strict=False,
                          history_max_age_seconds=resource_history.MAX_AGE_SECONDS), **floor)
        self.resource_floor = floor
        self.resource_history_max_age = floor['history_max_age_seconds']

    def _resource_floor_check(self, spec):
        """Refuse (422) a submit whose memory need is below max(observed max, p95) x margin for a
        covered handler. Insufficient history raises no floor; unreadable history disables the
        floor for this request and is stated in status, unless `strict`, which refuses by name."""
        floor, handler = self.resource_floor, spec['handler']
        if floor is None or not any(handler == p or p.endswith('.*') and handler.startswith(p[:-1])
                                    for p in floor['handlers']):
            return
        need = spec['need'].get('memory_bytes')
        if need is None:
            return
        try:
            with self.connect() as db:
                stats = resource_history.summary(db, self.clock(), self.resource_history_max_age,
                                                 handler=handler, same_declaration=False).get(handler, {})
        except sqlite3.Error as error:
            self.resource_floor_unavailable = type(error).__name__
            if floor['strict']:
                raise WorkloadError('resource_floor_unavailable: history unreadable (%s) and the floor is strict'
                                    % type(error).__name__, 503) from error
            return
        self.resource_floor_unavailable = None
        series = stats.get('memory_nonreclaimable_peak') or stats.get('memory_peak')
        if not series or series['n'] < floor['min_samples']:
            return
        observed = max(series['max'], series['p95'])
        minimum = math.ceil(observed*floor['margin'])
        if need < minimum:
            raise WorkloadError(
                'resource_floor: need.memory_bytes %s < floor %s (observed max %s, p95 %s over %s attempts, '
                'margin %s); raise the need or ask the operator to adjust resource_floor'
                % (need, minimum, series['max'], series['p95'], series['n'], floor['margin']), 422)

    def resource_audit(self):
        """Declaration audit from the bounded history: {flags, min_samples}, or the stated
        reason it could not be read. One read transaction however many handlers exist."""
        try:
            with self.connect() as db:
                history = resource_history.summary(db, self.clock(), self.resource_history_max_age)
        except sqlite3.Error as error:
            return {'available': False, 'reason': type(error).__name__, 'flags': []}
        return {'available': True, 'min_samples': resource_history.MIN_SAMPLES,
                'floor': 'off' if self.resource_floor is None else (
                    'unavailable: ' + self.resource_floor_unavailable if self.resource_floor_unavailable else 'on'),
                'flags': resource_history.audit(history)}

    def status(self):
        with self._decision_ledger_lock:
            failure = self._decision_ledger_failure
        degraded = failure is not None
        return {
            'resource_audit': self.resource_audit(),
            'metrics': dict(self.metrics_stats),
            'decision_ledger': {
                'enabled': self.decision_ledger is not None,
                'degraded': degraded,
                'reason': failure,
            },
            'observability_degraded': ['decision_ledger'] if degraded else [],
        }

    def reserve_remote_dispatch(self, provider, slots):
        """Reserve a configured GitHub provider slot and return one outbox row.

        The reservation is committed before the caller makes network I/O. A
        process restart changes stale `dispatching` rows to `dispatch_unknown`;
        it never blindly sends a duplicate workflow_dispatch.
        """
        now = self.clock()
        with self.transaction() as db:
            self._expire(db, now)
            db.execute("UPDATE github_remote_jobs SET state='terminal',reason='job ended before dispatch',updated=? "
                       "WHERE provider=? AND state='queued' AND job IN "
                       "(SELECT id FROM jobs WHERE state IN ('succeeded','failed','cancelled','expired'))",
                       (now, provider))
            active = db.execute("SELECT count(*) FROM github_remote_jobs WHERE provider=? "
                                "AND state IN ('dispatching','dispatch_unknown','running','cancel_requested')",
                                (provider,)).fetchone()[0]
            if active >= slots:
                return None
            row = db.execute("SELECT r.job,r.correlation,j.spec FROM github_remote_jobs r "
                             "JOIN jobs j ON j.id=r.job WHERE r.provider=? AND r.state='queued' "
                             "AND j.state='queued' ORDER BY j.created,j.id LIMIT 1", (provider,)).fetchone()
            if row is None:
                return None
            db.execute("UPDATE github_remote_jobs SET state='dispatching',dispatch_started=?,updated=? "
                       "WHERE job=? AND state='queued'", (now, now, row['job']))
            return dict(job_id=row['job'], correlation=row['correlation'], spec=json.loads(row['spec']))

    def remote_dispatch_unknown(self, job_id, *, reason=None):
        with self.transaction() as db:
            row = db.execute("SELECT state FROM github_remote_jobs WHERE job=?", (job_id,)).fetchone()
            if row is None:
                raise WorkloadError('unknown remote dispatch', 404)
            if row['state'] == 'dispatching':
                db.execute("UPDATE github_remote_jobs SET state='dispatch_unknown',reason=?,updated=? WHERE job=?",
                           (reason, self.clock(), job_id))

    def remote_dispatch_reconcile(self, provider, *, stale_after=30):
        """Return bounded dispatch rows awaiting run lookup and age abandoned sends."""
        now = self.clock()
        with self.transaction() as db:
            db.execute("UPDATE github_remote_jobs SET state='dispatch_unknown',reason='dispatch acknowledgement lost',updated=? "
                       "WHERE provider=? AND state='dispatching' AND dispatch_started<=?",
                       (now, provider, now-stale_after))
            rows = db.execute("SELECT r.job,r.correlation,r.state,r.run_id,r.run_attempt,r.run_status,r.reason,"
                              "j.state AS job_state,j.spec,j.fence FROM github_remote_jobs r "
                              "JOIN jobs j ON j.id=r.job WHERE r.provider=? AND r.state!='terminal' "
                              "AND r.state!='refused' ORDER BY r.created,r.job LIMIT 64", (provider,)).fetchall()
            return [dict(row, spec=json.loads(row['spec'])) for row in rows]

    def remote_bind_run(self, provider, job_id, correlation, run_id, run_attempt, *, input_digest=None, release_key=None):
        if (not isinstance(run_id, str) or not run_id.isdigit() or type(run_attempt) is not int or
                run_attempt != 1):
            raise WorkloadError('github_run_identity_invalid', 403)
        if (input_digest is None) != (release_key is None):
            raise WorkloadError('github_remote_release_identity_invalid', 400)
        now = self.clock()
        with self.transaction() as db:
            row = db.execute("SELECT r.*,j.spec AS job_spec FROM github_remote_jobs r "
                             "JOIN jobs j ON j.id=r.job WHERE r.job=?", (job_id,)).fetchone()
            if row is None or row['provider'] != provider or row['correlation'] != correlation:
                raise WorkloadError('github_remote_correlation_mismatch', 403)
            if row['state'] in ('terminal','refused'):
                raise WorkloadError('github_remote_attempt_not_live', 409)
            if input_digest is not None:
                spec = json.loads(row['job_spec'])
                if spec.get('input_digest') != input_digest or spec.get('key') != release_key:
                    raise WorkloadError('github_remote_release_identity_mismatch', 403)
            other = db.execute("SELECT job FROM github_remote_jobs WHERE provider=? AND run_id=? AND job!=?",
                               (provider, run_id, job_id)).fetchone()
            if other:
                raise WorkloadError('github_run_already_bound', 409)
            if row['run_id'] is not None and (row['run_id'] != run_id or row['run_attempt'] != run_attempt):
                raise WorkloadError('github_run_replay_refused', 409)
            state = 'cancel_requested' if row['state'] == 'cancel_requested' else 'running'
            db.execute("UPDATE github_remote_jobs SET state=?,run_id=?,run_attempt=?,run_status='in_progress',"
                       "reason=NULL,updated=? WHERE job=?", (state, run_id, run_attempt, now, job_id))
            return self._job(db, job_id)

    def remote_job_context(self, provider, job_id, correlation):
        with self.transaction() as db:
            self._expire(db, self.clock())
            row = db.execute("SELECT r.*,j.state AS job_state,j.spec,j.owner,j.fence FROM github_remote_jobs r "
                             "JOIN jobs j ON j.id=r.job WHERE r.job=?", (job_id,)).fetchone()
            if row is None or row['provider'] != provider or row['correlation'] != correlation:
                raise WorkloadError('github_remote_correlation_mismatch', 403)
            if row['state'] not in ('running',) or row['job_state'] != 'queued':
                raise WorkloadError('github_remote_job_not_claimable', 409)
            return dict(job_id=job_id, owner=row['owner'], fence=row['fence'], spec=json.loads(row['spec']),
                        correlation=row['correlation'], provider=row['provider'], run_id=row['run_id'],
                        run_attempt=row['run_attempt'])

    def remote_job_status(self, provider, job_id):
        with self.transaction() as db:
            self._expire(db, self.clock())
            row = db.execute("SELECT provider FROM github_remote_jobs WHERE job=?", (job_id,)).fetchone()
            if row is None or row['provider'] != provider:
                raise WorkloadError('github_remote_job_not_found', 404)
            return self._job(db, job_id)

    def remote_cancel_requests(self, provider):
        with closing(self.connect()) as db:
            return [dict(row) for row in db.execute(
                "SELECT job,correlation,run_id,run_attempt,run_status FROM github_remote_jobs "
                "WHERE provider=? AND state='cancel_requested' ORDER BY created LIMIT 64", (provider,))]

    def remote_run_status(self, provider, job_id, run_id, status, conclusion=None):
        if status not in ('queued','in_progress','completed'):
            raise WorkloadError('github_run_status_invalid', 400)
        now = self.clock()
        with self.transaction() as db:
            row = db.execute("SELECT r.*,j.state AS job_state FROM github_remote_jobs r "
                             "JOIN jobs j ON j.id=r.job WHERE r.job=?", (job_id,)).fetchone()
            if row is None or row['provider'] != provider or row['run_id'] != run_id:
                raise WorkloadError('github_run_status_mismatch', 409)
            db.execute("UPDATE github_remote_jobs SET run_status=?,updated=? WHERE job=?", (status, now, job_id))
            if status == 'completed' and row['job_state'] not in TERMINAL:
                reason = 'GitHub Actions run ended without a Harmony completion'
                if conclusion:
                    reason += ' ('+str(conclusion)[:64]+')'
                raw = self._terminal_result(db, job_id, reason)
                db.execute("UPDATE attempts SET state='cleanup',result=COALESCE(result,?) WHERE job=? AND state='running'",
                           (raw, job_id))
                db.execute("UPDATE workers SET ready=0 WHERE id IN "
                           "(SELECT worker FROM attempts WHERE job=? AND state='cleanup')", (job_id,))
                db.execute("UPDATE jobs SET state='failed',reason=?,result=?,cause=?,updated=? WHERE id=? "
                           "AND state IN ('queued','running')",
                           (reason, raw, encode(causes.make("worker_lost", {"remote_conclusion": str(conclusion)[:64]}),
                                                causes.CAUSE_BYTES), now, job_id))
            cleanup = db.execute("SELECT count(*) FROM attempts WHERE job=? AND state IN ('running','cleanup')",
                                 (job_id,)).fetchone()[0]
            if status == 'completed' and cleanup == 0:
                db.execute("UPDATE github_remote_jobs SET state='terminal',reason=?,updated=? WHERE job=?",
                           (conclusion or 'completed', now, job_id))
            return self._job(db, job_id)

    # A GitHub runner's worker grant lives only as long as its run: once the run is completed and the attempt's lease
    # has been expired this long, no worker can ever report its cleanup, so the authority ends it. Without this one
    # unconfirmed cleanup held the provider slot forever and every later job waited "no fresh worker" (2026-12-13).
    REMOTE_CLEANUP_GRACE_S = 600

    def remote_finalize_cleanup(self):
        now = self.clock()
        with self.transaction() as db:
            orphaned = db.execute(
                "SELECT a.* FROM attempts a JOIN github_remote_jobs r ON r.job=a.job "
                "WHERE r.state IN ('running','cancel_requested') AND r.run_status='completed' "
                "AND a.state='cleanup' AND a.expires<=? LIMIT 64", (now-self.REMOTE_CLEANUP_GRACE_S,)).fetchall()
            for row in orphaned:
                db.execute("UPDATE attempts SET state='ended',result=COALESCE(result,?) WHERE id=? AND state='cleanup'",
                           (self._terminal_result(db, row["job"], "remote run completed without a cleanup report"),
                            row["id"]))
                self._release_environment_writer(db, row, now)
                logging.warning('github_remote_cleanup_orphaned: job=%s attempt=%s worker=%s',
                                row["job"], row["id"], row["worker"])
            db.execute("UPDATE github_remote_jobs SET state='terminal',updated=? WHERE state IN ('running','cancel_requested') "
                       "AND run_status='completed' AND NOT EXISTS "
                       "(SELECT 1 FROM attempts a WHERE a.job=github_remote_jobs.job AND a.state IN ('running','cleanup'))",
                       (now,))

    def connect(self):
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=30000")
        return db

    @contextmanager
    def transaction(self):
        db = self.connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except RefusedAfterCommit:
            # A refusal that must not undo the housekeeping done on the way to it (a lease expiry cascade).
            db.commit()
            raise
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def add_handlers(self, names):
        """Install more handler ids without a restart. Add-only: removing one could strand
        queued jobs, so a smaller set is the caller's refusal. One reference swap, so a
        request reads either the old set or the new one."""
        self.handlers = self.handlers | set(names)

    def recover(self):
        """Call once at service startup, not whenever a client opens the store."""
        with self.transaction() as db:
            db.execute("UPDATE workers SET ready=0")
            self._expire(db, self.clock())

    def _job(self, db, job_id, owner=None, *, project_success=True):
        row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None or (owner is not None and row["owner"] != owner):
            raise WorkloadError("job not found", 404)
        result = dict(row)
        # Source metadata is exposed only through the bounded owner projection.
        result.pop('source_provenance', None)
        result.pop('source_observed', None)
        if not result.get('environment_handle'):
            result.pop('environment_handle', None)
        result["labels"] = json.loads(result["labels"] or "{}")
        # Only the latest reported progress is kept; absent means never reported. The times in it are
        # the authority's own clock, never the handler's (openspec attempt-progress-reporting).
        latest = db.execute("SELECT progress,progress_reported,progress_changed,phase_started,progress_dropped FROM attempts "
                            "WHERE job=? AND progress IS NOT NULL ORDER BY fence DESC LIMIT 1", (job_id,)).fetchone()
        if latest:
            result["progress"] = json.loads(latest["progress"])
            for key, column in (("reported_at", "progress_reported"), ("changed_at", "progress_changed"),
                                ("phase_started_at", "phase_started")):
                if latest[column] is not None:
                    result["progress"][key] = latest[column]
            # Reports over the attempt's token bucket: coalesced (latest wins), never refused.
            result["progress"]["dropped"] = latest["progress_dropped"] or 0
        # Where the newest attempt is and since when. `activity_at` is the authority time of the last
        # heartbeat that saw the attempt's log files grow (no text), for handlers that report no progress.
        newest = db.execute("SELECT created,worker,fence,activity_at FROM attempts WHERE job=? "
                            "ORDER BY fence DESC LIMIT 1", (job_id,)).fetchone()
        if newest:
            result["attempt"] = dict(started_at=newest["created"], worker=newest["worker"],
                                     fence=newest["fence"])
            if newest["activity_at"] is not None:
                result["attempt"]["activity_at"] = newest["activity_at"]
        result["spec"] = json.loads(result["spec"])
        if "attempt" in result:
            result["attempt"]["handler"] = result["spec"].get("handler")
            result["progress_verdict"] = self._progress_verdict(db, result, result["spec"], self.clock())
            if result["progress_verdict"] is None:
                del result["progress_verdict"]
            if result["state"] == "running":
                bound, source = self.attempt_wall_clock(result["spec"])
                elapsed = self.clock() - result["attempt"]["started_at"]
                result["wall_clock"] = dict(limit_seconds=bound, source=source, elapsed_seconds=round(elapsed, 1),
                                            remaining_seconds=round(max(0.0, bound - elapsed), 1))
        result["result"] = json.loads(result["result"]) if result["result"] else None
        result["cause"] = json.loads(result["cause"]) if result.get("cause") else None
        if project_success and result["state"] == "succeeded":
            completion = result["result"] if isinstance(result["result"], dict) else {}
            terminal = causes.completion_success_metadata(completion, need=result["spec"].get("need"))
            completion.update(terminal)
            result["result"] = completion
            result["reason"] = terminal["reason"]
            result["cause"] = terminal["cause"]
        if result["cause"] is None and result["state"] in TERMINAL:
            # A row ended before causes existed says so; it is not `unknown`.
            result["cause_reason"] = "predates_causes"
        if result["state"] == "queued" and not result.get("reason") and self.compilation_policy is not None:
            # Placement runs only when a fresh worker claims, so a job whose workers are all refused at report by
            # an unusable compilation policy would wait with no verdict at all. Name the cause instead.
            from .placement import _policy_cause
            cause = _policy_cause(self.compilation_policy, self.clock())
            if cause:
                result["reason"] = "not placed: no worker has claimed" + cause
        result["placement"] = json.loads(result["placement"]) if result.get("placement") else None
        # What placement avoids on a retry, and what a caller creating the
        # NEXT job after this one failed carries forward. None unless the last
        # verdict was an infrastructure outcome.
        result["failure_signature"] = failure_signature(result["result"])
        result["attempts"] = [dict(a) for a in db.execute(
            "SELECT id,worker,boot,host,fence,state,expires,compilation,environment_generation,decision_id "
            "FROM attempts WHERE job=? ORDER BY fence",
            (job_id,))]
        for attempt in result['attempts']:
            attempt['compilation'] = json.loads(attempt['compilation']) if attempt['compilation'] else None
        remote = db.execute("SELECT provider,correlation,state,run_id,run_attempt,run_status,reason "
                            "FROM github_remote_jobs WHERE job=?", (job_id,)).fetchone()
        if remote:
            result['remote_execution'] = dict(remote)
        if result.get('environment_handle'):
            env = db.execute('SELECT handle,purpose,profile,state,generation,last_outcome,bytes_used '
                             'FROM task_environments WHERE handle=?', (result['environment_handle'],)).fetchone()
            if env:
                result['environment'] = dict(env)
        return result

    def _running(self, db, owner):
        return db.execute("SELECT count(*) FROM attempts a JOIN jobs j ON a.job=j.id "
                          "WHERE j.owner=? AND a.state='running'", (owner,)).fetchone()[0]

    def principal_status(self, owner):
        """The caller's cap and current running count for the job list (J.4)."""
        principal = self.principals.get(owner)
        with self.transaction() as db:
            self._expire(db, self.clock())
            return {"max_running": principal.max_running if principal else None,
                    "running": self._running(db, owner)}

    @property
    def environment_retention_enabled(self):
        return bool(self.limits.environment_idle_seconds and self.limits.environment_generation_seconds)

    def capabilities(self, owner, allowed_handlers):
        """Small authenticated capability response; unsupported is never inferred."""
        allowed = set(allowed_handlers)
        environment_handlers = self.environment_handlers
        enrolled = sorted(handler for handler, policy in environment_handlers.items()
                          if handler in allowed and policy['purpose'] in ('development', 'task_e2e')
                          and self.environment_retention_enabled)
        forbidden = sorted(handler for handler, policy in environment_handlers.items()
                           if handler in allowed and policy['purpose'] in ('full_e2e', 'publishing', 'release'))
        result = dict(versions=[1, 2, 3, 4], causes=dict(version=1, kinds=sorted(causes.KINDS)),
            deadlines=dict(version=1, max_queue_seconds=[30, 86400], progress_deadline_seconds=[30, 86400],
                           max_attempt_seconds=[30, self.limits.attempt_ceiling(None)[0]]),
            wall_clock=dict(version=1, max_attempt_seconds=self.limits.max_attempt_seconds,
                            max_queue_age_seconds=self.limits.max_queue_age_seconds,
                            exceptions={h: e['max_attempt_seconds'] for h, e in
                                        sorted(self.limits.wall_clock_exceptions.items())}),
            scopes=dict(
            version=1, lease_default_seconds=self.limits.scope_lease_default_seconds,
            lease_min_seconds=self.limits.scope_lease_min_seconds,
            lease_max_seconds=self.limits.scope_lease_max_seconds, jobs_per_scope=self.limits.scope_jobs,
            scopes_per_owner=self.limits.scopes_per_owner), environments=dict(version=1, handlers=enrolled,
                                                             forbidden_handlers=forbidden))
        result['principal'] = owner
        result['build_delivery'] = dict(version=1, resource_profiles=1, local_artifacts=1, read_handoff=1)
        encode(result, 8192)
        return result

    def _environment_policy(self, spec):
        reference = spec.get('environment')
        if reference is None:
            return None
        policy = self.environment_handlers.get(spec['handler'])
        if policy is None:
            raise WorkloadError('environment_unsupported: handler is not enrolled', 409)
        if policy['purpose'] in ('full_e2e', 'publishing', 'release'):
            raise WorkloadError('environment_scope_forbidden', 403)
        if policy['purpose'] not in ('development', 'task_e2e'):
            raise WorkloadError('environment_unsupported: handler purpose is not eligible', 409)
        if not self.environment_retention_enabled:
            raise WorkloadError('environment_retention_disabled', 503)
        if policy['purpose'] == 'task_e2e':
            selected = spec['payload'].get('check_ids')
            if (not isinstance(selected, list) or not selected or len(selected) > 64 or
                    any(not isinstance(item, str) or not re.fullmatch(
                        r'[a-z0-9][a-z0-9_-]*\.[a-z0-9][a-z0-9_-]*', item) for item in selected) or
                    len(set(selected)) != len(selected)):
                raise WorkloadError('environment_scope_forbidden: task E2E requires bounded exact check IDs', 403)
            known = policy.get('check_ids')
            if known is not None and (not set(selected).issubset(known) or set(selected) == set(known)):
                raise WorkloadError('environment_scope_forbidden: task E2E selection is outside its installed allowlist', 403)
        allowed_modes = policy.get('payload_modes', ())
        if allowed_modes and spec['payload'].get('mode') not in allowed_modes:
            raise WorkloadError('environment_scope_forbidden: payload mode is not enrolled for reuse', 403)
        return policy

    def validate_submission(self, owner, request, *, allowed_handlers=None):
        """Validate schema and installed-purpose policy before callers upload source."""
        name(owner, 'owner')
        spec = submission(request, self.handlers if allowed_handlers is None else
                          self.handlers.intersection(allowed_handlers), self.limits)
        self._environment_policy(spec)
        self._resource_floor_check(spec)
        return spec

    def _environment_row(self, db, handle, principal=None, *, delegated_owner=None):
        row = db.execute('SELECT * FROM task_environments WHERE handle=?', (handle,)).fetchone()
        if (row is None or principal is not None and row['principal'] != principal or
                delegated_owner is not None and row['delegated_owner'] != delegated_owner):
            raise WorkloadError('environment not found', 404)
        if (row['idle_expires'] <= self.clock() or row['generation_expires'] <= self.clock()) and \
                not db.execute("SELECT 1 FROM jobs WHERE environment_handle=? AND state IN ('queued','running') LIMIT 1",
                               (handle,)).fetchone():
            raise WorkloadError('environment not found', 404)
        return row

    def _environment_view(self, db, row):
        result = {key: row[key] for key in ('handle', 'purpose', 'profile', 'state', 'generation',
            'last_job', 'last_input_digest', 'last_outcome', 'bytes_used', 'created', 'updated',
            'last_used', 'idle_expires', 'generation_expires')}
        result['replicas'] = [dict(replica) for replica in db.execute(
            'SELECT host,profile,compatibility,generation,state,bytes_used,last_used,seen '
            'FROM task_environment_replicas WHERE handle=? ORDER BY last_used DESC,host LIMIT 2',
            (row['handle'],))]
        encoded = encode(result, 16*1024)
        return json.loads(encoded)

    def get_environment(self, principal, handle):
        if not isinstance(handle, str) or not __import__('re').fullmatch(r'[a-f0-9]{32}', handle):
            raise WorkloadError('invalid environment handle')
        with self.transaction() as db:
            now = self.clock()
            self._expire(db, now)
            self._expire_environments(db, now)
            row = self._environment_row(db, handle, principal)
            return self._environment_view(db, row)

    def _expire_environments(self, db, now):
        """Delete only a bounded batch; unset/zero retention never deletes."""
        stale = db.execute("SELECT e.handle,e.writer_attempt,e.generation,e.profile,e.writer_job,e.updated,"
                           "a.id AS attempt_id,a.host,a.environment_generation,a.state AS attempt_state,w.seen "
                           "FROM task_environments e LEFT JOIN attempts a ON a.id=e.writer_attempt "
                           "LEFT JOIN workers w ON w.id=a.worker "
                           "WHERE e.writer_attempt IS NOT NULL ORDER BY e.updated,e.handle LIMIT ?",
                           (self.limits.environment_sweep_rows,)).fetchall()
        stale_writers, stale_replicas = [], []
        for row in stale:
            ended = row['attempt_state'] in (None, 'ended')
            abandoned = row['attempt_state'] == 'cleanup' and (
                row['seen'] is None or row['seen'] <= now-self.limits.cleanup_seconds)
            if ended or abandoned:
                stale_writers.append((row['handle'], row['writer_attempt'], row['generation']))
                if row['host']:
                    stale_replicas.append((row['handle'], row['host']))
        if stale_writers:
            values = ','.join('('+','.join('?' for _ in range(3))+')' for _ in stale_writers)
            db.execute("UPDATE task_environments SET state='rebuild_required',compatibility=NULL,"
                       'writer_job=NULL,writer_attempt=NULL,affinity_started=NULL,updated=? '
                       f'WHERE (handle,writer_attempt,generation) IN (VALUES {values})',
                       (now, *(value for row in stale_writers for value in row)))
        if stale_replicas:
            values = ','.join('('+','.join('?' for _ in range(2))+')' for _ in stale_replicas)
            db.execute("UPDATE task_environment_replicas SET state='rebuild_required',compatibility=NULL,seen=? "
                       f'WHERE (handle,host) IN (VALUES {values})',
                       (now, *(value for row in stale_replicas for value in row)))
        idle, absolute = self.limits.environment_idle_seconds, self.limits.environment_generation_seconds
        if not idle or not absolute:
            return 0
        rows = db.execute('SELECT handle FROM task_environments WHERE idle_expires<=? OR generation_expires<=? '
                          'ORDER BY min(idle_expires,generation_expires),handle LIMIT ?',
                          (now, now, self.limits.environment_sweep_rows)).fetchall()
        if rows:
            handles = [row['handle'] for row in rows]
            placeholders = ','.join('?' for _ in handles)
            db.execute('DELETE FROM task_environments WHERE handle IN ('+placeholders+') AND NOT EXISTS '
                       '(SELECT 1 FROM jobs WHERE jobs.environment_handle=task_environments.handle '
                       "AND jobs.state IN ('queued','running')) AND writer_attempt IS NULL AND NOT EXISTS "
                       "(SELECT 1 FROM attempts a JOIN jobs j ON j.id=a.job WHERE j.environment_handle=? "
                       "AND a.state IN ('running','cleanup'))", (*handles, *handles))
        return len(rows)

    def _resolve_environment(self, db, owner, spec, now, job_id):
        reference = spec.get('environment')
        if reference is None:
            return None
        policy = self._environment_policy(spec)
        delegated_owner = spec.get('labels', {}).get('owner', '')
        if 'handle' in reference:
            row = self._environment_row(db, reference['handle'], owner, delegated_owner=delegated_owner)
            if row['profile'] != policy['profile'] or row['purpose'] != policy['purpose']:
                raise WorkloadError('environment_profile_mismatch', 409)
            handle = row['handle']
        else:
            environment_key = reference['key']
            row = db.execute('SELECT * FROM task_environments WHERE principal=? AND delegated_owner=? '
                             'AND environment_key=?', (owner, delegated_owner, environment_key)).fetchone()
            if row and (row['idle_expires'] <= now or row['generation_expires'] <= now) and not db.execute(
                    "SELECT 1 FROM jobs WHERE environment_handle=? AND state IN ('queued','running') LIMIT 1",
                    (row['handle'],)).fetchone():
                db.execute('DELETE FROM task_environments WHERE handle=?', (row['handle'],))
                row = None
            if row is None:
                count = db.execute('SELECT count(*) FROM task_environments').fetchone()[0]
                owner_count = db.execute('SELECT count(*) FROM task_environments WHERE principal=? AND delegated_owner=?',
                                         (owner, delegated_owner)).fetchone()[0]
                if count >= self.limits.environment_registry or owner_count >= self.limits.environments_per_owner:
                    raise WorkloadError('environment_registry_capacity', 429)
                idle, absolute = self.limits.environment_idle_seconds, self.limits.environment_generation_seconds
                handle = uuid.uuid4().hex
                encode(dict(principal=owner, delegated_owner=delegated_owner, key=environment_key,
                            purpose=policy['purpose'], profile=policy['profile']), 4096)
                db.execute('INSERT INTO task_environments(handle,principal,delegated_owner,environment_key,purpose,profile,'
                           'state,generation,last_job,last_input_digest,replicas,bytes_used,created,updated,last_used,'
                           'idle_expires,generation_expires) VALUES(?,?,?,?,?,?,'
                           "'empty',0,?,?, '[]',0,?,?,?,?,?)",
                           (handle, owner, delegated_owner, environment_key, policy['purpose'], policy['profile'],
                            job_id, spec['input_digest'], now, now, now, now+idle, now+absolute))
            else:
                if row['profile'] != policy['profile'] or row['purpose'] != policy['purpose']:
                    raise WorkloadError('environment_profile_mismatch', 409)
                handle = row['handle']
        db.execute('UPDATE task_environments SET last_job=?,last_input_digest=?,updated=?,last_used=?,idle_expires=? '
                   'WHERE handle=?', (job_id, spec['input_digest'], now, now,
                                      now+self.limits.environment_idle_seconds, handle))
        return self._environment_row(db, handle, owner, delegated_owner=delegated_owner)

    def submit(self, owner, request, *, allowed_handlers=None, provenance=None):
        from .provenance import SourceProvenance
        if provenance is not None and not isinstance(provenance, SourceProvenance):
            raise WorkloadError('provenance_authority_record_invalid')
        source_record = provenance.record() if provenance is not None else None
        spec = self.validate_submission(owner, request, allowed_handlers=allowed_handlers)
        if source_record is not None and (source_record['principal'] != owner or
                source_record['owner'] != (spec.get('labels', {}).get('owner') or owner)):
            raise WorkloadError('provenance_authority_scope_mismatch', 403)
        provider = self.execution_providers.get(spec['handler'])
        if provider is not None:
            selector = dict(spec['selector'])
            reserved = 'harmony.execution.provider'
            if reserved in selector and selector[reserved] != provider:
                raise WorkloadError('execution provider is operator configured', 403)
            selector[reserved] = provider
            spec['selector'] = selector
            spec['execution_provider'] = provider
        # `describe` and `origin` are advisory display text: a resubmission of the same key from another
        # pane (or by a submitter that predates them) is the same request, not a conflicting one.
        hashed = dict(spec, labels={k: v for k, v in spec.get('labels', {}).items() if k not in ('describe', 'origin')})
        if not hashed['labels']:
            hashed.pop('labels')
        if source_record is not None:
            # Stamp affects idempotency, but is never copied into permanent
            # spec/payload/labels: expiry can actually remove the source join.
            hashed['_source_provenance'] = source_record
        scope = spec.get('scope')
        scope_lease_seconds = None
        if scope is not None:
            # The lease is the owner's heartbeat cadence, not part of WHAT is requested: a resubmission
            # with another lease is the same request.
            scope = dict(scope)
            scope_lease_seconds = scope.pop('lease_seconds', None)
            hashed['scope'] = scope
            spec['scope'] = scope
        digest = identity(hashed)
        now = self.clock()
        with self.transaction() as db:
            # Expiry runs first so a scope whose lease has lapsed is already closed when it is consulted.
            self._expire(db, now)
            old = db.execute("SELECT id,request_hash,scope FROM jobs WHERE owner=? AND request_key=?",
                             (owner, spec["key"])).fetchone()
            if old:
                if old["request_hash"] != digest:
                    raise WorkloadError("idempotency key already names different inputs", 409)
                # A replay into a closed scope is refused, not answered with the corpse: the caller's
                # retry loop must learn the owner it works for is gone, never read "cancelled" as an
                # infrastructure fault to retry.
                if old["scope"] is not None and self._scope_state(db, owner, old["scope"]) == 'closed':
                    raise ScopeClosed(old["scope"])
                return self._job(db, old["id"])
            if scope is not None:
                self._admit_to_scope(db, owner, scope['key'], scope_lease_seconds, now)
            intent = spec.get('handler_release_intent')
            if intent is not None:
                registry = getattr(self, 'handler_registry', None)
                if registry is None:
                    raise WorkloadError('handler_release_registry_unavailable', 503)
                if intent['selection'] == 'default':
                    digest_map = registry._defaults(db)
                    release_digest = digest_map.get(spec['handler'])
                    reason = 'registry_default'
                else:
                    release_digest = intent['release_digest']
                    reason = 'explicit_digest'
                release = db.execute('SELECT handler_id,release_digest,manifest FROM handler_releases '
                                     'WHERE handler_id=? AND release_digest=?',
                                     (spec['handler'], release_digest)).fetchone()
                if release is None:
                    raise WorkloadError('handler_release_unavailable', 409)
                manifest = json.loads(release['manifest'])
                spec['handler_release'] = dict(handler_id=release['handler_id'],
                    release_digest=release['release_digest'], execution_contract=manifest['execution_contract'],
                    payload_schema=manifest['payload_schema'], result_schema=manifest['result_schema'],
                    selection_reason=reason)
                if intent['selection'] == 'default':
                    # The same generation's defaults for other platforms: the job is accepted with the whole set,
                    # placement pins the one the chosen worker advertises (openspec handler-platform-defaults).
                    from .handler_registry import variant_digests
                    variants = []
                    for variant in sorted(variant_digests(digest_map, spec['handler']).values()):
                        row = db.execute('SELECT handler_id,release_digest,manifest FROM handler_releases '
                                         'WHERE handler_id=? AND release_digest=?', (spec['handler'], variant)).fetchone()
                        if row is None:
                            raise WorkloadError('handler_release_unavailable', 409)
                        other = json.loads(row['manifest'])
                        variants.append(dict(handler_id=row['handler_id'], release_digest=row['release_digest'],
                            execution_contract=other['execution_contract'], payload_schema=other['payload_schema'],
                            result_schema=other['result_schema'], selection_reason='registry_platform_default',
                            platform=other['platform'], architecture=other['architecture']))
                    if variants:
                        spec['handler_release_variants'] = variants
            self._expire_environments(db, now)
            self._prune(db, now)
            principal = self.principals.get(owner)
            if (principal is not None and principal.on_cap == "refuse"
                    and principal.max_running is not None):
                running = self._running(db, owner)
                if running >= principal.max_running:
                    raise WorkloadError(f"principal at max_running ({running})", 429)
            active = db.execute("SELECT count(*) FROM jobs WHERE state IN ('queued','running')").fetchone()[0]
            total = db.execute("SELECT count(*) FROM jobs").fetchone()[0]
            if active >= self.limits.active_jobs or total >= self.limits.active_jobs + self.limits.terminal_jobs:
                raise WorkloadError("job storage capacity exhausted", 429)
            jid = uuid.uuid4().hex
            db.execute("INSERT INTO jobs(id,owner,request_key,request_hash,spec,state,created,updated,labels,retain,scope) "
                       "VALUES(?,?,?,?,?,'queued',?,?,?,?,?)",
                       (jid, owner, spec["key"], digest, encode(spec), now, now,
                        encode(spec.get("labels", {})), spec["retain"], scope['key'] if scope else None))
            if source_record is not None:
                db.execute('UPDATE jobs SET source_provenance=?,source_observed=? WHERE id=?',
                           (encode(source_record), now, jid))
            env = self._resolve_environment(db, owner, spec, now, jid)
            if env is not None:
                db.execute('UPDATE jobs SET environment_handle=? WHERE id=?', (env['handle'], jid))
            if provider is not None:
                db.execute("INSERT INTO github_remote_jobs(job,provider,correlation,state,created,updated) "
                           "VALUES(?,?,?,'queued',?,?)",
                           (jid, provider, uuid.uuid4().hex, now, now))
            return self._job(db, jid)

    def get(self, owner, job_id):
        from .shared_access import read_job
        with self.transaction() as db:
            self._expire(db, self.clock())
            return read_job(self, db, owner, job_id)

    def list_jobs(self, owner, limit=100):
        limit = max(1, min(int(limit), 20))
        with self.transaction() as db:
            self._expire(db, self.clock())
            ids = [r[0] for r in db.execute("SELECT id FROM jobs WHERE owner=? ORDER BY created DESC LIMIT ?",
                                            (owner, limit))]
            return [self._job(db, jid, owner) for jid in ids]

    def identity_workers(self):
        """One bounded read of current worker registrations for identity export."""
        with self.transaction() as db:
            rows = db.execute(
                "SELECT id, host, seen FROM workers ORDER BY id LIMIT ?",
                (self.limits.workers,),
            ).fetchall()
        return [dict(id=row["id"], host=row["host"], seen=row["seen"]) for row in rows]

    def handler_capacity(self, handler, draining=()):
        """How many workers could take a new `handler` job now: ready, fresh (the
        placement freshness window), serving the handler, and not draining.

        A caller sizing its own outstanding work reads this instead of keeping a
        number in its config that goes stale whenever a worker is added or retired.

        `ready_workers` counts SEATS; `admissible` (capacity.py) counts the jobs those seats could
        run at once under placement's ledger, with a per-host breakdown and its `basis`. Callers
        sizing concurrency should prefer `admissible`; `ready_workers` keeps its meaning.
        """
        from .capacity import admissible
        name(handler, 'handler')
        with self.transaction() as db:
            now = self.clock()
            rows = db.execute("SELECT id, report FROM workers WHERE ready=1 AND seen>? ORDER BY id",
                              (now-self.limits.fresh_seconds,)).fetchall()
            answer = admissible(db, now, self.limits, self.principals, self.compilation_policy, handler,
                                draining=draining)
        workers = sum(1 for row in rows if row['id'] not in draining
                      and handler in json.loads(row['report']).get('handlers', ()))
        return dict(answer, handler=handler, ready_workers=workers, fresh_seconds=self.limits.fresh_seconds)

    def register(self, worker_id, host_id, boot, report, *, cleaned=()):
        """Worker credential binds worker+host at the HTTP boundary.

        cleaned is proof from the worker's local journal/process reconciliation,
        never inferred merely because an attempt vanished from a report.
        """
        for value, field in ((worker_id, "worker"), (host_id, "host"), (boot, "boot")):
            name(value, field)
        if self.compilation_policy is not None and host_id not in self.remote_hosts.values():
            try:
                host_id = self.compilation_policy.physical_host(host_id, self.clock())
            except WorkloadError as error:
                self.policy_refusals[worker_id] = dict(code=str(error), at=self.clock(), host=host_id)
                raise
            self.policy_refusals.pop(worker_id, None)
        if not isinstance(report, dict) or set(report) - {"capacity", "available", "labels", "handlers", "ready", "host",
                                                          "environment_profiles", "environment_replicas", "handler_inventory",
                                                          "handler_activation_failures", "handler_gc_receipts",
                                                          "handler_platform_skips",
                                                          "disk_unavailable", "cpu_signal", "unit", "device_fences",
                                                          "local_artifacts", "execution_limit"}:
            raise WorkloadError("invalid worker report")
        capacity, available = resources(report.get("capacity")), resources(report.get("available"))
        tags = labels(report.get("labels", {}))
        handlers = report.get("handlers")
        if not isinstance(handlers, list) or not handlers or len(handlers) > 64:
            raise WorkloadError("worker must name installed handlers")
        for handler in handlers:
            if name(handler, "handler") not in self.handlers:
                raise WorkloadError("unknown worker handler")
        if not isinstance(report.get("ready"), bool) or len(cleaned) > self.limits.claims_per_worker:
            raise WorkloadError("invalid readiness or cleanup report")
        body = dict(capacity=capacity, available=available, labels=tags, handlers=sorted(set(handlers)),
                    ready=report["ready"])
        if 'local_artifacts' in report:
            if type(report['local_artifacts']) is not bool:
                raise WorkloadError('invalid local artifact capability')
            body['local_artifacts'] = report['local_artifacts']
        if 'execution_limit' in report:
            limit = resources(report['execution_limit'])
            if any(value > capacity.get(key, 0) for key, value in limit.items()):
                raise WorkloadError('worker execution limit exceeds offered capacity')
            body['execution_limit'] = limit
        if 'disk_unavailable' in report:
            body['disk_unavailable'] = validate_disk_unavailable(report['disk_unavailable'])
        if 'cpu_signal' in report:
            body['cpu_signal'] = validate_cpu_signal(report['cpu_signal'])
        if 'device_fences' in report:
            body['device_fences'] = validate_device_fences(report['device_fences'])
        if 'handler_inventory' in report:
            from .handler_release import validate_worker_inventory
            inventory = validate_worker_inventory(report['handler_inventory'])
            if any(item['handler_id'] not in body['handlers'] for item in inventory['releases']):
                raise WorkloadError('handler_worker_inventory_roster_mismatch')
            failures = report.get('handler_activation_failures', [])
            if (not isinstance(failures, list) or len(failures) > 16 or
                    any(not isinstance(item, dict) or set(item) != {'generation', 'release_digest', 'reason'} or
                        type(item['generation']) is not int or item['generation'] < 0 or
                        not re.fullmatch(r'[a-f0-9]{64}', item['release_digest']) or
                        not isinstance(item['reason'], str) or not item['reason'] or len(item['reason']) > 160
                        for item in failures)):
                raise WorkloadError('handler_activation_failures_invalid')
            body['handler_inventory'] = inventory
            body['handler_activation_failures'] = failures
            skips = report.get('handler_platform_skips', [])
            if (not isinstance(skips, list) or len(skips) > 16 or
                    any(not isinstance(item, dict) or set(item) != {
                        'generation', 'handler_id', 'release_digest', 'reason', 'release_platform',
                        'release_architecture'} or
                        type(item['generation']) is not int or item['generation'] < 0 or
                        not re.fullmatch(r'[a-f0-9]{64}', str(item['release_digest'])) or
                        item['reason'] != 'platform_not_supported' or
                        any(not isinstance(item[key], str) or not 0 < len(item[key]) <= 64
                            for key in ('handler_id', 'release_platform', 'release_architecture'))
                        for item in skips)):
                raise WorkloadError('handler_platform_skips_invalid')
            body['handler_platform_skips'] = skips
            receipts = report.get('handler_gc_receipts', [])
            if not isinstance(receipts, list) or len(receipts) > 16:
                raise WorkloadError('handler_gc_receipts_invalid')
            for item in receipts:
                if (not isinstance(item, dict) or set(item) != {
                        'outcome', 'reason', 'generation', 'examined', 'deleted', 'bytes_reclaimed',
                        'deleted_digests', 'reference_evidence'} or
                        item['outcome'] not in ('complete', 'refused') or
                        item['reason'] is not None and (not isinstance(item['reason'], str) or len(item['reason']) > 160) or
                        type(item['generation']) is not int or item['generation'] < 0 or
                        any(type(item[key]) is not int or item[key] < 0 for key in ('examined', 'deleted', 'bytes_reclaimed')) or
                        not isinstance(item['deleted_digests'], list) or len(item['deleted_digests']) > 256 or
                        any(not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest)
                            for digest in item['deleted_digests']) or
                        item['reference_evidence'] not in ('complete', 'unavailable')):
                    raise WorkloadError('handler_gc_receipts_invalid')
            body['handler_gc_receipts'] = receipts
        if 'unit' in report:  # deployment-unit parts the worker runs (unit.py); absent on legacy workers
            from .unit import validate_report as validate_unit_report
            body['unit'] = validate_unit_report(report['unit'])
        profiles = report.get('environment_profiles', {})
        if not isinstance(profiles, dict) or len(profiles) > 32:
            raise WorkloadError('invalid environment profile report')
        body['environment_profiles'] = {}
        for profile, compatibility in profiles.items():
            name(profile, 'environment profile')
            if not isinstance(compatibility, str) or not re.fullmatch(r'[a-f0-9]{64}', compatibility):
                raise WorkloadError('invalid environment profile compatibility')
            body['environment_profiles'][profile] = compatibility
        replicas = report.get('environment_replicas', [])
        if not isinstance(replicas, list) or len(replicas) > 64:
            raise WorkloadError('invalid environment replica report')
        body['environment_replicas'] = []
        seen_handles = set()
        for replica in replicas:
            if not isinstance(replica, dict) or set(replica) != {
                    'handle', 'profile', 'compatibility', 'generation', 'state', 'bytes_used', 'last_used'}:
                raise WorkloadError('invalid environment replica report')
            handle, profile = replica['handle'], replica['profile']
            if not isinstance(handle, str) or not re.fullmatch(r'[a-f0-9]{32}', handle) or handle in seen_handles:
                raise WorkloadError('invalid or duplicate environment replica handle')
            name(profile, 'environment profile')
            compatibility = replica['compatibility']
            if compatibility is not None and (not isinstance(compatibility, str) or
                    not re.fullmatch(r'[a-f0-9]{64}', compatibility)):
                raise WorkloadError('invalid environment replica compatibility')
            generation, used, last_used = replica['generation'], replica['bytes_used'], replica['last_used']
            if (isinstance(generation, bool) or not isinstance(generation, int) or generation < 0 or
                    isinstance(used, bool) or not isinstance(used, int) or not 0 <= used <= 32*1024**3 or
                    isinstance(last_used, bool) or not isinstance(last_used, (int, float)) or
                    not math.isfinite(last_used) or last_used < 0 or replica['state'] not in ('parked', 'rebuild_required')):
                raise WorkloadError('invalid environment replica measurements')
            if profile not in body['environment_profiles']:
                raise WorkloadError('environment replica profile is not declared by worker')
            seen_handles.add(handle)
            body['environment_replicas'].append(dict(handle=handle, profile=profile,
                compatibility=compatibility, generation=generation, state=replica['state'],
                bytes_used=used, last_used=last_used))
        if report.get("host") is not None:
            body["host"] = host_view(report["host"])
        raw = encode(body, self.limits.record_bytes)
        now = self.clock()
        with self.transaction() as db:
            self._expire(db, now)
            old = db.execute("SELECT * FROM workers WHERE id=?", (worker_id,)).fetchone()
            if old and old["host"] != host_id:
                raise WorkloadError("worker identity cannot change physical host", 409)
            if not old and db.execute("SELECT count(*) FROM workers").fetchone()[0] >= self.limits.workers:
                raise WorkloadError("worker capacity exhausted", 429)
            if old and old["boot"] != boot:
                for a in db.execute("SELECT * FROM attempts WHERE worker=? AND state='running'", (worker_id,)):
                    self._abandon(db, a, now, "worker session changed")
            inventory = body.get('handler_inventory')
            if inventory is not None and inventory['releases']:
                digests = [item['release_digest'] for item in inventory['releases']]
                placeholders = ','.join('?' for _ in digests)
                known = db.execute(f'SELECT handler_id,release_digest,manifest FROM handler_releases '
                                   f'WHERE release_digest IN ({placeholders})', digests).fetchall()
                installed = {(row['handler_id'], row['release_digest']): json.loads(row['manifest']) for row in known}
                for item in inventory['releases']:
                    manifest = installed.get((item['handler_id'], item['release_digest']))
                    # A digest can outlive its authority catalog row on a worker's
                    # bounded local cache. It remains observable but cannot match
                    # a new assignment unless a live job or default still owns it.
                    if (manifest is not None and (item['execution_contract'] != manifest['execution_contract'] or
                            item['payload_schema'] != manifest['payload_schema'] or
                            item['result_schema'] != manifest['result_schema'])):
                        raise WorkloadError('handler_worker_inventory_unknown_release', 409)
            db.execute("INSERT INTO workers(id,host,boot,report,seen,ready) VALUES(?,?,?,?,?,0) "
                       "ON CONFLICT(id) DO UPDATE SET boot=excluded.boot,report=excluded.report,seen=excluded.seen",
                       (worker_id, host_id, boot, raw, now))
            environment_cleanup = []
            if 'environment_replicas' in report:
                reported = body['environment_replicas']
                reported_handles = {item['handle'] for item in reported}
                profiles = sorted(body['environment_profiles'])
                if profiles:
                    profile_placeholders = ','.join('?' for _ in profiles)
                    profile_params = (host_id, *profiles)
                    if reported_handles:
                        handle_placeholders = ','.join('?' for _ in reported_handles)
                        db.execute(f"DELETE FROM task_environment_replicas WHERE host=? "
                                   f"AND profile IN ({profile_placeholders}) "
                                   f"AND handle NOT IN ({handle_placeholders})",
                                   (*profile_params, *sorted(reported_handles)))
                    else:
                        db.execute(f"DELETE FROM task_environment_replicas WHERE host=? "
                                   f"AND profile IN ({profile_placeholders})", profile_params)
                if reported_handles:
                    placeholders = ','.join('?' for _ in reported_handles)
                    handles = sorted(reported_handles)
                    environment_rows = db.execute(
                        f"SELECT e.handle,e.generation,e.writer_attempt,a.host AS writer_host,"
                        f"count(r.host) AS other_hosts "
                        f"FROM task_environments e LEFT JOIN task_environment_replicas r "
                        f"ON r.handle=e.handle AND r.host!=? "
                        "LEFT JOIN attempts a ON a.id=e.writer_attempt "
                        f"WHERE e.handle IN ({placeholders}) "
                        "GROUP BY e.handle,e.generation,e.writer_attempt,a.host",
                        (host_id, *handles)).fetchall()
                    environments = {row['handle']: row for row in environment_rows}
                    existing_rows = db.execute(
                        f"SELECT handle FROM task_environment_replicas WHERE host=? AND handle IN ({placeholders})",
                        (host_id, *handles)).fetchall()
                    existing_handles = {row['handle'] for row in existing_rows}
                    host_rows = db.execute('SELECT count(*) FROM task_environment_replicas WHERE host=?',
                                            (host_id,)).fetchone()[0]
                else:
                    environments, existing_handles = {}, set()
                    host_rows = db.execute('SELECT count(*) FROM task_environment_replicas WHERE host=?',
                                            (host_id,)).fetchone()[0]
                candidates = []
                preserved_handles = set()
                for replica in reported:
                    handle = replica['handle']
                    environment = environments.get(handle)
                    if environment is None:
                        environment_cleanup.append(dict(handle=handle, generation=replica['generation']))
                        continue  # stale disk state is never a scheduler cache hit
                    if replica['generation'] != environment['generation']:
                        if (environment['writer_attempt'] is not None and
                                environment['writer_host'] == host_id and
                                replica['generation'] < environment['generation'] and
                                replica['state'] == 'parked'):
                            # A newer writer on this physical host may reuse
                            # the prior generation. Do not delete its source
                            # before the assigned worker can inspect it.
                            preserved_handles.add(handle)
                            continue
                        environment_cleanup.append(dict(handle=handle, generation=replica['generation']))
                        continue  # returning hosts must reclaim superseded local bytes
                    if (replica['state'] != 'parked' or environment['writer_attempt'] is not None):
                        continue  # uncommitted and fenced generations are not cache hits
                    if environment['other_hosts'] >= 2:
                        raise WorkloadError('environment replica registry capacity exhausted', 429)
                    candidates.append((handle, host_id, replica['profile'], replica['compatibility'],
                                       replica['generation'], replica['state'], replica['bytes_used'],
                                       replica['last_used'], now))
                candidate_handles = {row[0] for row in candidates}
                stale_handles = existing_handles - candidate_handles - preserved_handles
                if stale_handles:
                    stale_sql = ','.join('?' for _ in stale_handles)
                    db.execute(f'DELETE FROM task_environment_replicas WHERE host=? AND handle IN ({stale_sql})',
                               (host_id, *sorted(stale_handles)))
                new_rows = sum(1 for row in candidates if row[0] not in existing_handles)
                if host_rows - len(stale_handles) + new_rows > 64:
                    raise WorkloadError('environment replica registry capacity exhausted', 429)
                if candidates:
                    values = ','.join('('+','.join('?' for _ in range(9))+')' for _ in candidates)
                    db.execute('INSERT INTO task_environment_replicas(handle,host,profile,compatibility,generation,state,'
                               'bytes_used,last_used,seen) VALUES '+values+
                               ' ON CONFLICT(handle,host) DO UPDATE SET profile=excluded.profile,'
                               'compatibility=excluded.compatibility,generation=excluded.generation,'
                               'state=excluded.state,bytes_used=excluded.bytes_used,last_used=excluded.last_used,'
                               'seen=excluded.seen', tuple(value for row in candidates for value in row))
            for aid in cleaned:
                row = db.execute("SELECT * FROM attempts WHERE id=? AND worker=?", (aid, worker_id)).fetchone()
                if row is None:
                    raise WorkloadError("unknown cleanup attempt", 409)
                if row["state"] == "running":
                    self._abandon(db, row, now, "worker confirmed process stopped")
                # Structural backstop: no attempt row may end without a result,
                # whatever path moved it to cleanup.
                db.execute("UPDATE attempts SET state='ended',result=COALESCE(result,?) WHERE id=? AND state='cleanup'",
                           (self._terminal_result(db, row["job"], "cleanup ended without a worker result"), aid))
                self._release_environment_writer(db, row, now)
            dirty = db.execute("SELECT count(*) FROM attempts WHERE worker=? AND state='cleanup'", (worker_id,)).fetchone()[0]
            ready = bool(body["ready"] and not dirty)
            db.execute("UPDATE workers SET ready=? WHERE id=?", (ready, worker_id))
            return {"worker": worker_id, "boot": boot, "ready": ready,
                    "cleanup": [r[0] for r in db.execute("SELECT id FROM attempts WHERE worker=? AND state='cleanup'", (worker_id,))],
                    "environment_cleanup": environment_cleanup}

    def _worker(self, db, worker, boot):
        row = db.execute("SELECT * FROM workers WHERE id=? AND boot=?", (worker, boot)).fetchone()
        if row is None:
            raise WorkloadError("worker session is not current", 409)
        return row

    def claim(self, worker, boot, *, job_id=None):
        from .placement import place
        now = self.clock()
        records = []
        assignment = None
        with self.transaction() as db:
            self._expire(db, now)
            self._expire_environments(db, now)
            current = self._worker(db, worker, boot)
            if not current["ready"] or now - current["seen"] > self.limits.fresh_seconds:
                return None
            # A lost poll reply must return the SAME assignment until completion.
            query = "SELECT * FROM attempts WHERE worker=? AND boot=? AND state='running'"
            params = [worker, boot]
            if job_id is not None:
                query += ' AND job=?'
                params.append(job_id)
            existing = db.execute(query+' ORDER BY created LIMIT 1', params).fetchone()
            if existing:
                return self._assignment(db, existing)
            records = place(db, now, self.limits, self.principals, self.compilation_policy,
                            only_job_id=job_id,
                            emitter_id=(self.decision_emitter_id
                                        if self.decision_ledger is not None else None))
            query = "SELECT * FROM attempts WHERE worker=? AND boot=? AND state='running'"
            params = [worker, boot]
            if job_id is not None:
                query += ' AND job=?'
                params.append(job_id)
            assigned = db.execute(query+' ORDER BY created LIMIT 1', params).fetchone()
            assignment = self._assignment(db, assigned) if assigned else None
        for record in records:
            self.record_decision(record)
        return assignment

    def _assignment(self, db, attempt):
        job = self._job(db, attempt["job"])
        result = {"job_id": job["id"], "attempt_id": attempt["id"],
                 "decision_id": attempt["decision_id"], "fence": attempt["fence"],
                 "lease_remaining": max(0, attempt["expires"] - self.clock()),
                 "expires": attempt["expires"], "worker": attempt["worker"], "boot": attempt["boot"],
                 "owner": job["owner"], "spec": job["spec"],
                 "memory_claim": attempt["memory_claim"],
                 "compilation": json.loads(attempt['compilation']) if attempt['compilation'] else None}
        if attempt['handler_release']:
            result['handler_release'] = json.loads(attempt['handler_release'])
        elif job['spec'].get('handler_release'):
            result['handler_release'] = job['spec']['handler_release']
        if job.get('environment_handle'):
            env = db.execute('SELECT * FROM task_environments WHERE handle=?',
                             (job['environment_handle'],)).fetchone()
            owner_scope = hashlib.sha256((job['owner'] + '\0' + env['delegated_owner']).encode()).hexdigest()
            result['environment'] = dict(handle=env['handle'], purpose=env['purpose'], profile=env['profile'],
                generation=attempt['environment_generation'], compatibility=env['compatibility'],
                owner_scope=owner_scope, queue_seconds=max(0, self.clock()-job['created']),
                replicas=[dict(replica) for replica in db.execute(
                    'SELECT host,profile,compatibility,generation,state,bytes_used,last_used,seen '
                    'FROM task_environment_replicas WHERE handle=? ORDER BY last_used DESC,host LIMIT 2',
                    (env['handle'],))])
        return result

    def _compilation_live(self, db, attempt, now):
        receipt = json.loads(attempt['compilation']) if attempt['compilation'] else None
        job = db.execute('SELECT spec FROM jobs WHERE id=?', (attempt['job'],)).fetchone()
        spec = json.loads(job['spec'])
        required = self.compilation_policy and self.compilation_policy.required(spec['handler'])
        if required or receipt:
            if self.compilation_policy is None or receipt is None:
                raise WorkloadError('compilation_policy_grant_missing', 409)
            # authorize() raises when the host lost any class this handler
            # needs (narrowing, host removal, expiry). A new revision that still
            # grants every admitted class is a widening or a no-op for this
            # attempt: it keeps running, and its receipt keeps the ADMITTING
            # revision as evidence. Bumping the revision used to kill every
            # running compile attempt fleet-wide (2026-10-02, four e2e attempts).
            current = self.compilation_policy.authorize(attempt['host'], spec['handler'], now).receipt()
            if any(current[key] != receipt.get(key) for key in ('version', 'host', 'classes')):
                raise WorkloadError('compilation_policy_grant_changed', 409)
        return spec, receipt

    def verify_compilation(self, worker, boot, attempt_id, fence, *, input_digest, compilation_class):
        now = self.clock()
        with self.transaction() as db:
            self._expire(db, now)
            self._worker(db, worker, boot)
            attempt = db.execute("SELECT * FROM attempts WHERE id=? AND worker=? AND boot=? "
                                 "AND fence=? AND state='running'", (attempt_id, worker, boot, fence)).fetchone()
            if attempt is None:
                raise WorkloadError('compilation_attempt_not_live', 409)
            spec, receipt = self._compilation_live(db, attempt, now)
            if receipt is None or compilation_class not in receipt['classes']:
                raise WorkloadError('compilation_class_not_reserved', 403)
            if spec['input_digest'] != input_digest:
                raise WorkloadError('compilation_input_mismatch', 409)
            return dict(**receipt, job_id=attempt['job'], attempt_id=attempt_id,
                        decision_id=attempt['decision_id'], fence=fence,
                        worker=worker, boot=boot, input_digest=input_digest,
                        resources=json.loads(attempt['need']), execution_resources=spec['need'],
                        expires=attempt['expires'])

    def heartbeat(self, worker, boot, attempt_id, fence, *, progress=None, activity=None):
        now = self.clock()
        activity = validate_activity(activity) if activity is not None else None
        latest = encode(validate_progress(progress), self.limits.record_bytes) if progress is not None else None
        with self.transaction() as db:
            self._expire(db, now)
            self._worker(db, worker, boot)
            attempt = db.execute("SELECT * FROM attempts WHERE id=? AND worker=? AND boot=? AND fence=? AND state='running'",
                                 (attempt_id, worker, boot, fence)).fetchone()
            if not attempt:
                raise WorkloadError("execution lease is no longer valid", 409)
            self._compilation_live(db, attempt, now)
            # A valid lease heartbeat is proof of life. The worker's main thread sends no worker/report while it
            # prepares an attempt (input transfer, source unpack, task-environment build: minutes), so without this a
            # worker that just claimed a job reads as offline after `fresh_seconds` and a rollout soak, the roster and
            # claim freshness all take busy for silent. Only `seen` moves: the report (capacity, handlers) stays as
            # the worker last sent it.
            db.execute("UPDATE workers SET seen=? WHERE id=? AND boot=? AND seen<?", (now, worker, boot, now))
            expires = now + self.limits.lease_seconds
            # A heartbeat without progress leaves the last reported value in
            # place; progress is an overwrite, never an append.
            # `progress_changed` is when the reported progress last DIFFERED: the clock of the opt-in
            # progress deadline. A heartbeat repeating the same document does not move it.
            # Per-attempt token bucket (size from the handler's max_per_period, else DEFAULT_BUCKET):
            # a report over budget is held as the single pending document, the latest winning, and
            # published when a token returns; it is counted in `dropped`, never refused.
            period = self._contract(db, json.loads(db.execute("SELECT spec FROM jobs WHERE id=?",
                                                              (attempt["job"],)).fetchone()["spec"])
                                    ).get("max_per_period", DEFAULT_BUCKET)
            capacity, rate = period["count"], period["count"]/period["seconds"]
            tokens = attempt["bucket_tokens"]
            tokens = capacity if tokens is None else min(capacity, tokens + max(0, now - (attempt["bucket_at"] or now))*rate)
            candidate, pending, dropped = latest, attempt["progress_pending"], attempt["progress_dropped"] or 0
            if candidate is None:
                candidate = pending
            if candidate is not None and candidate == attempt["progress"]:
                pending = None  # a repeat of the published document: nothing to publish, no token spent
            elif candidate is not None and tokens >= 1:
                tokens, pending = tokens - 1, None
            elif candidate is not None:
                pending, candidate = candidate, None
                dropped += 1 if latest is not None else 0
            changed = candidate is not None and candidate != attempt["progress"]
            phase_moved = candidate is not None and (
                attempt["progress"] is None or json.loads(attempt["progress"])["phase"] != json.loads(candidate)["phase"])
            db.execute("UPDATE attempts SET expires=?,progress=COALESCE(?,progress),"
                       "progress_changed=CASE WHEN ? THEN ? ELSE progress_changed END,"
                       "progress_reported=CASE WHEN ? THEN ? ELSE progress_reported END,"
                       "phase_started=CASE WHEN ? THEN ? ELSE phase_started END,"
                       "activity_at=CASE WHEN ? THEN ? ELSE activity_at END,"
                       "progress_pending=?,progress_dropped=?,bucket_tokens=?,bucket_at=? WHERE id=?",
                       (expires, candidate, changed, now, candidate is not None, now, phase_moved, now,
                        activity is not None, now, pending, dropped, tokens, now, attempt_id))
            return {"expires": expires, "lease_remaining": self.limits.lease_seconds}

    def complete(self, worker, boot, attempt_id, fence, *, input_digest, outcome, result,
                  environment_receipt=None, handler_result_identity=None):
        if outcome not in ("succeeded", "product_failure", "infrastructure"):
            raise WorkloadError("invalid outcome")
        now = self.clock()
        outcome_record = None
        with self.transaction() as db:
            self._expire(db, now)
            self._worker(db, worker, boot)
            a = db.execute("SELECT * FROM attempts WHERE id=? AND worker=? AND boot=? AND fence=?",
                           (attempt_id, worker, boot, fence)).fetchone()
            if not a:
                raise WorkloadError("unknown attempt", 409)
            # Read raw persisted result fields here: replay reconciliation below
            # must distinguish metadata actually committed from a read projection.
            job = self._job(db, a["job"], project_success=False)
            if job["spec"]["input_digest"] != input_digest:
                raise WorkloadError("result input digest differs from assignment", 409)
            # The attempt's pinned descriptor when it has one: a job accepted with platform variants runs the one
            # placement matched to this worker, not necessarily the primary.
            expected_release = (json.loads(a['handler_release']) if a['handler_release']
                                else job['spec'].get('handler_release'))
            if expected_release is not None:
                from .handler_release import validate_result_identity
                identity = validate_result_identity(handler_result_identity)
                expected_identity = {key: expected_release[key] for key in (
                    'handler_id', 'release_digest', 'execution_contract', 'payload_schema', 'result_schema')}
                if identity['handler_release'] != expected_identity:
                    raise WorkloadError('handler_result_release_identity_mismatch', 409)
                if any(identity[key] != expected for key, expected in dict(job_id=job['id'],
                    attempt_id=attempt_id, fence=fence, worker=worker, boot=boot,
                    input_digest=input_digest).items()):
                    raise WorkloadError('handler_result_identity_mismatch', 409)
            elif handler_result_identity is not None:
                raise WorkloadError('unexpected_handler_release_identity', 400)
            result = self._declared_metrics(result, expected_release)
            completion = {"outcome": outcome, "input_digest": input_digest, "result": result}
            if expected_release is not None:
                completion['handler_result_identity'] = identity
            env_handle = job.get('environment_handle')
            env = None
            if env_handle:
                if a['environment_generation'] is None:
                    raise WorkloadError('environment_generation_missing', 409)
                env = db.execute('SELECT * FROM task_environments WHERE handle=?', (env_handle,)).fetchone()
                if env is None:
                    raise WorkloadError('environment_writer_fenced', 409)
                receipt = validate_environment_receipt(
                    environment_receipt, handle=env_handle, generation=a['environment_generation'],
                    profile=env['profile'], source_digest=input_digest)
                completion['environment_receipt'] = receipt
            elif environment_receipt is not None:
                raise WorkloadError('unexpected_environment_receipt', 400)
            # The worker receipt is the only evidence that can support a positive
            # terminal classification. Missing counters are unknown, never zero.
            success_terminal = None
            if outcome == "succeeded":
                success_terminal = causes.success_metadata(result, need=job["spec"]["need"])
                if success_terminal is None:
                    raise WorkloadError("successful_completion_receipt_invalid", 409)
                completion.update(success_terminal)
            breach = _limit_breach(result, job["spec"]["need"])
            if outcome == "succeeded" and breach is not None:
                raise WorkloadError("successful_completion_receipt_invalid", 409)
            raw = encode(completion, self.limits.record_bytes)
            if a["state"] == "ended" and a["result"] == raw:
                return job  # Idempotent acknowledgement, including infrastructure retry.
            if (outcome == "succeeded" and a["state"] == "ended" and job["state"] == "succeeded" and
                    a["result"] == encode({key: value for key, value in completion.items()
                                           if key not in ("attribution", "reason", "cause")},
                                          self.limits.record_bytes)):
                # A pre-metadata server may have committed this same receipt before
                # its response was lost. Upgrade the canonical job projection from
                # the receipt on replay, while preserving the original attempt bytes.
                old_job_result = job.get("result") if isinstance(job.get("result"), dict) else {}
                if (old_job_result.get("attribution") != success_terminal["attribution"] or
                        old_job_result.get("reason") != success_terminal["reason"] or
                        job.get("cause") != success_terminal["cause"]):
                    db.execute("UPDATE jobs SET result=?,reason=?,cause=?,updated=? WHERE id=?",
                               (raw, success_terminal["reason"], encode(success_terminal["cause"], causes.CAUSE_BYTES),
                                now, job["id"]))
                    job = self._job(db, job["id"])
                return job
            if a["state"] != "running" or job["fence"] != fence or job["state"] != "running":
                raise WorkloadError("attempt has been fenced", 409)
            if env is not None and (env['writer_job'] != job['id'] or env['writer_attempt'] != attempt_id or
                                    env['generation'] != a['environment_generation']):
                raise WorkloadError('environment_writer_fenced', 409)
            from .artifacts import validate_artifacts
            validate_artifacts(db, job['owner'], result, job_id=job['id'], attempt_id=attempt_id, now=now)
            # complete is sent only AFTER owned processes/containers are stopped.
            db.execute("UPDATE attempts SET state='ended',result=? WHERE id=?", (raw, attempt_id))
            if env is not None:
                parked = receipt['state'] == 'parked'
                db.execute('UPDATE task_environments SET state=?,compatibility=?,last_outcome=?,last_job=?,'
                           'last_input_digest=?,bytes_used=?,last_used=?,updated=?,idle_expires=?,'
                           'writer_job=NULL,writer_attempt=NULL WHERE handle=? AND writer_attempt=? AND generation=?',
                           (receipt['state'], receipt['compatibility'] if parked else None,
                            receipt['reuse_outcome'], job['id'], input_digest, receipt['bytes_used'], now, now,
                            now+self.limits.environment_idle_seconds, env_handle, attempt_id,
                            a['environment_generation']))
                if parked:
                    db.execute('INSERT INTO task_environment_replicas(handle,host,profile,compatibility,generation,state,'
                               'bytes_used,last_used,seen) VALUES(?,?,?,?,?,'\
                               "'parked',?,?,?) ON CONFLICT(handle,host) DO UPDATE SET "
                               'profile=excluded.profile,compatibility=excluded.compatibility,'
                               'generation=excluded.generation,state=excluded.state,bytes_used=excluded.bytes_used,'
                               'last_used=excluded.last_used,seen=excluded.seen',
                               (env_handle, a['host'], env['profile'], receipt['compatibility'],
                                a['environment_generation'], receipt['bytes_used'], now, now))
                else:
                    db.execute("UPDATE task_environment_replicas SET state='rebuild_required',compatibility=NULL,seen=? "
                               'WHERE handle=? AND host=?', (now, env_handle, a['host']))
            state = "succeeded" if outcome == "succeeded" else "failed"
            reason = success_terminal["reason"] if success_terminal is not None else None
            job_raw, cause = raw, None
            # a["need"] is the ADMIT vector (placement charge); the enforced caps are the job's own need.
            resource_history.record(db, build_delivery.history_key(job["spec"]["handler"], job["spec"].get('resource_profile')), attempt_id, result,
                                    "resource_limit" if outcome == "infrastructure" and breach else outcome,
                                    job["spec"]["need"], now, max_age=self.resource_history_max_age, admit=a["need"])
            build_delivery.record_build(db, job['spec'], a['host'], attempt_id, result, outcome, now)
            if outcome == "infrastructure" and breach:
                # The attempt hit a limit the JOB declared (its own need is the
                # execution cap). A retry runs the same spec into the same cap,
                # and near the line only by luck gets through: end the job and
                # name the fix. Not a product failure; still no retry.
                reason = breach["detail"]
                # The typed cause rides on the job result; the attempt keeps the raw completion.
                job_raw = encode(dict(completion, cause=breach), self.limits.record_bytes)
            elif outcome == "infrastructure" and self._spent(db, job["id"], fence) < self.limits.attempts:
                state, reason = "queued", "infrastructure retry"
            if state != "queued":
                derived = (success_terminal["cause"] if success_terminal is not None else
                           causes.derive(outcome, result, breach=breach, fence=self._spent(db, job["id"], fence),
                                         attempts=self.limits.attempts))
                # A handler that failed on its own code says what broke instead of leaving `reason` empty.
                reason = reason or causes.reason_of(derived)
                cause = encode(derived, causes.CAUSE_BYTES)
            db.execute("UPDATE jobs SET state=?,result=?,reason=?,cause=?,updated=? WHERE id=?",
                       (state, job_raw, reason, cause, now, job["id"]))
            result_job = self._job(db, job["id"])
            if self.decision_ledger is not None and a['decision_id']:
                outcome_record = completion_record(
                    now=now, emitter_id=self.decision_emitter_id,
                    decision_id=a['decision_id'], kind=job['spec']['handler'],
                    owner=job['owner'], job_id=job['id'], attempt_id=attempt_id,
                    worker=worker, environment_handle=env_handle,
                    environment_generation=a['environment_generation'],
                    attempt_seconds=now-a['created'], product_outcome=outcome,
                    job_state=state, environment_receipt=completion.get('environment_receipt'),
                    cause_kind=json.loads(cause)['kind'] if cause else None)
        if outcome_record is not None:
            self.record_decision(outcome_record)
        return result_job

    def cancel(self, owner, job_id):
        with self.transaction() as db:
            job = self._job(db, job_id, owner)
            if job["state"] not in TERMINAL:
                self._cancel_job(db, job_id, "cancelled by owner", self.clock(), causes.make("cancelled_by_owner"))
            return self._job(db, job_id)

    def _cancel_job(self, db, job_id, reason, now, cause):
        """End one non-terminal job: the single implementation behind owner cancel and scope close.
        A running attempt moves to `cleanup` and its worker is held until it reports clean."""
        raw = self._terminal_result(db, job_id, reason)
        db.execute("UPDATE attempts SET state='cleanup',result=COALESCE(result,?) WHERE job=? AND state='running'",
                   (raw, job_id))
        db.execute("UPDATE workers SET ready=0 WHERE id IN (SELECT worker FROM attempts WHERE job=? AND state='cleanup')", (job_id,))
        db.execute("UPDATE jobs SET state='cancelled',reason=?,result=?,cause=?,updated=? WHERE id=?",
                   (reason, raw, encode(cause, causes.CAUSE_BYTES), now, job_id))
        remote = db.execute("SELECT state FROM github_remote_jobs WHERE job=?", (job_id,)).fetchone()
        if remote:
            state = 'terminal' if remote['state'] == 'queued' else 'cancel_requested'
            db.execute("UPDATE github_remote_jobs SET state=?,reason='job cancelled',updated=? WHERE job=? "
                       "AND state!='terminal'", (state, now, job_id))

    # ---- work scopes (openspec work-scopes-and-cascade-cancel) ------------------------------------

    def _scope_state(self, db, owner, key):
        row = db.execute("SELECT state FROM scopes WHERE owner=? AND key=?", (owner, key)).fetchone()
        return row["state"] if row else None

    def _admit_to_scope(self, db, owner, key, lease_seconds, now):
        """Open the scope on first use, refuse a closed one, bound its size, and renew its lease."""
        row = db.execute("SELECT * FROM scopes WHERE owner=? AND key=?", (owner, key)).fetchone()
        if row is not None and row["state"] == 'closed':
            raise ScopeClosed(key)
        limits = self.limits
        if row is None:
            open_scopes = db.execute("SELECT count(*) FROM scopes WHERE owner=? AND state='open'", (owner,)).fetchone()[0]
            if open_scopes >= limits.scopes_per_owner:
                raise WorkloadError("scope_capacity: %d open scopes" % open_scopes, 429)
            lease = lease_seconds if lease_seconds is not None else float(limits.scope_lease_default_seconds)
            db.execute("INSERT INTO scopes(owner,key,state,lease_seconds,lease_expires,created,updated) "
                       "VALUES(?,?,'open',?,?,?,?)", (owner, key, lease, now + lease, now, now))
            return
        held = db.execute("SELECT count(*) FROM jobs WHERE owner=? AND scope=?", (owner, key)).fetchone()[0]
        if held >= limits.scope_jobs:
            raise WorkloadError("scope_capacity: scope holds %d jobs" % held, 429)
        lease = lease_seconds if lease_seconds is not None else row["lease_seconds"]
        db.execute("UPDATE scopes SET lease_seconds=?,lease_expires=?,updated=? WHERE owner=? AND key=?",
                   (lease, now + lease, now, owner, key))

    def _close_scope(self, db, owner, key, reason, by, now):
        """The one close: explicit, by lease expiry, and by the janitor all land here.

        Idempotent. Closing an unknown scope creates it closed, so a slow submitter that opens it later
        is refused: a cancel cannot lose a race with the first submit."""
        row = db.execute("SELECT * FROM scopes WHERE owner=? AND key=?", (owner, key)).fetchone()
        if row is not None and row["state"] == 'closed':
            return dict(json.loads(row["close_result"] or '{}'), state='closed', replayed=True)
        reason = (reason or 'closed')
        if len(reason) > 512:
            reason = reason[:509] + '...'
        cancelled = cleanup = 0
        jobs = list(db.execute("SELECT id,state FROM jobs WHERE owner=? AND scope=?", (owner, key)))
        terminal = sum(1 for j in jobs if j["state"] in TERMINAL)
        text = "scope %s closed: %s" % (key, reason)
        for job in jobs:
            if job["state"] in TERMINAL:
                continue
            running = db.execute("SELECT 1 FROM attempts WHERE job=? AND state='running'", (job["id"],)).fetchone()
            self._cancel_job(db, job["id"], text[:512], now,
                             causes.make("scope_closed", {"scope": key, "closed_by": by, "reason": reason[:160]}))
            cancelled += 1
            cleanup += 1 if running else 0
        result = dict(cancelled=cancelled, running_cleanup=cleanup, already_terminal=terminal)
        if row is None:
            db.execute("INSERT INTO scopes(owner,key,state,close_reason,closed_by,close_result,created,updated) "
                       "VALUES(?,?,'closed',?,?,?,?,?)", (owner, key, reason, by, encode(result), now, now))
        else:
            db.execute("UPDATE scopes SET state='closed',close_reason=?,closed_by=?,close_result=?,lease_expires=NULL,"
                       "updated=? WHERE owner=? AND key=?", (reason, by, encode(result), now, owner, key))
        logging.getLogger(__name__).warning(
            "scope_closed owner=%s key=%s by=%s reason=%s cancelled=%d cleanup=%d terminal=%d",
            owner, key, by, reason, cancelled, cleanup, terminal)
        return dict(result, state='closed', replayed=False)

    def close_scope(self, owner, key, reason=None, by=None):
        key = scope_key(key)
        if reason is not None and not isinstance(reason, str):
            raise WorkloadError("scope close reason must be text")
        with self.transaction() as db:
            self._expire(db, self.clock())
            return self._close_scope(db, owner, key, reason, by or owner, self.clock())

    def renew_scope(self, owner, key, lease_seconds=None):
        key = scope_key(key)
        lease_seconds = scope_lease(lease_seconds, self.limits) if lease_seconds is not None else None
        now = self.clock()
        with self.transaction() as db:
            self._expire(db, now)
            row = db.execute("SELECT * FROM scopes WHERE owner=? AND key=?", (owner, key)).fetchone()
            if row is None:
                raise WorkloadError("scope_not_found", 404)
            if row["state"] == 'closed':
                # The owner learns it lost the scope on its next renewal, not by silence.
                raise ScopeClosed(key)
            lease = lease_seconds if lease_seconds is not None else row["lease_seconds"]
            db.execute("UPDATE scopes SET lease_seconds=?,lease_expires=?,updated=? WHERE owner=? AND key=?",
                       (lease, now + lease, now, owner, key))
            return self._scope_view(db, owner, key)

    def get_scope(self, owner, key):
        key = scope_key(key)
        with self.transaction() as db:
            self._expire(db, self.clock())
            return self._scope_view(db, owner, key)

    def _scope_view(self, db, owner, key):
        row = db.execute("SELECT * FROM scopes WHERE owner=? AND key=?", (owner, key)).fetchone()
        if row is None:
            raise WorkloadError("scope_not_found", 404)
        counts = {"queued": 0, "running": 0, "succeeded": 0, "failed": 0, "cancelled": 0, "expired": 0}
        for state, n in db.execute("SELECT state,count(*) FROM jobs WHERE owner=? AND scope=? GROUP BY state", (owner, key)):
            counts[state] = n
        view = dict(row)
        view["close_result"] = json.loads(view["close_result"]) if view["close_result"] else None
        view["jobs"] = counts
        return view

    def withdraw(self, owner, job_id):
        """Owner cancel that only ever ends a job NO worker has attempted.

        `cancel` fences a running attempt and holds its worker in cleanup, so a
        caller that merely changed its mind about WHICH input to run (a newer
        snapshot superseded a queued job) must not race a claim with it. This
        decides inside the same IMMEDIATE transaction that `claim` takes: a
        job that is queued with zero attempts ends `cancelled`; any other job is
        returned unchanged, and the caller reads `state` to learn which.
        """
        with self.transaction() as db:
            job = self._job(db, job_id, owner)
            attempted = db.execute("SELECT count(*) FROM attempts WHERE job=?", (job_id,)).fetchone()[0]
            if job["state"] == "queued" and attempted == 0:
                raw = self._terminal_result(db, job_id, "withdrawn by owner before any attempt")
                db.execute("UPDATE jobs SET state='cancelled',reason='withdrawn by owner before any attempt',result=?,cause=?,updated=? WHERE id=?",
                           (raw, encode(causes.make("cancelled_by_owner", {"withdrawn": True}), causes.CAUSE_BYTES),
                            self.clock(), job_id))
                db.execute("UPDATE github_remote_jobs SET state='terminal',reason='job withdrawn before dispatch',updated=? "
                           "WHERE job=? AND state='queued'", (self.clock(), job_id))
            return self._job(db, job_id)

    def _worker_losses(self, db, job_id):
        """How many of this job's attempts ended because their worker went dark."""
        return sum(1 for row in db.execute("SELECT result FROM attempts WHERE job=? AND result IS NOT NULL", (job_id,))
                   if ((json.loads(row["result"]) or {}).get("result") or {}).get("worker_loss") is True)

    def _spent(self, db, job_id, fence):
        """Attempts that count against `limits.attempts`: all but the excused worker losses."""
        return fence - min(self._worker_losses(db, job_id), self.limits.worker_losses)

    def _terminal_result(self, db, job_id, reason):
        """The verdict every terminal row must carry. Absence and failure must
        never look alike: an abandoned attempt names what ended it."""
        spec = json.loads(db.execute("SELECT spec FROM jobs WHERE id=?", (job_id,)).fetchone()["spec"])
        return encode({"outcome": "infrastructure", "input_digest": spec.get("input_digest"),
                       "result": {"error": "abandoned", "detail": reason, "artifacts": []}},
                      self.limits.record_bytes)

    def _abandon(self, db, attempt, now, reason):
        lost = json.loads(self._terminal_result(db, attempt["job"], reason))
        lost["result"]["worker_loss"] = True
        raw = encode(lost, self.limits.record_bytes)
        # COALESCE: the first terminal reason for an attempt is the true one.
        db.execute("UPDATE attempts SET state='cleanup',result=COALESCE(result,?) WHERE id=?", (raw, attempt["id"]))
        db.execute("UPDATE workers SET ready=0 WHERE id=?", (attempt["worker"],))
        state = "queued" if self._spent(db, attempt["job"], attempt["fence"]) < self.limits.attempts else "failed"
        if state == "queued":
            reason = ("requeued: worker %s went dark (%s), loss %d; %d do not count as attempts"
                      % (attempt["worker"], reason, self._worker_losses(db, attempt["job"]),
                         self.limits.worker_losses))
        cause = (encode(causes.make("worker_lost", {"detail": reason[:160], "worker": attempt["worker"]}),
                        causes.CAUSE_BYTES) if state == "failed" else None)
        db.execute("UPDATE jobs SET state=?,reason=?,result=?,cause=?,updated=? WHERE id=? AND fence=? AND state='running'",
                   (state, reason, raw, cause, now, attempt["job"], attempt["fence"]))

    def _release_environment_writer(self, db, attempt, now):
        """Release a retained replica only after the worker proves cleanup."""
        job = db.execute('SELECT environment_handle FROM jobs WHERE id=?', (attempt['job'],)).fetchone()
        handle = job['environment_handle'] if job else None
        if not handle or attempt['environment_generation'] is None:
            return
        changed = db.execute("UPDATE task_environments SET state='rebuild_required',compatibility=NULL,"
                             'writer_job=NULL,writer_attempt=NULL,updated=?,last_used=?,affinity_started=NULL '
                             'WHERE handle=? AND writer_attempt=? AND generation=?',
                             (now, now, handle, attempt['id'], attempt['environment_generation'])).rowcount
        if changed:
            db.execute("UPDATE task_environment_replicas SET state='rebuild_required',compatibility=NULL,seen=? "
                       'WHERE handle=? AND host=?', (now, handle, attempt['host']))

    def _expire(self, db, now):
        from .provenance import expire
        expire(db, now, self.limits.provenance_seconds)
        # A scope whose owner stopped renewing is closed by the same code as an explicit close. LIMIT bounds
        # the work per call; the remainder is closed by the next call or by sweep().
        for lapsed in list(db.execute("SELECT owner,key FROM scopes WHERE state='open' AND lease_expires IS NOT NULL "
                                      "AND lease_expires<=? ORDER BY lease_expires LIMIT 16", (now,))):
            self._close_scope(db, lapsed["owner"], lapsed["key"], "lease expired", "authority", now)
        for job in list(db.execute("SELECT id,spec,state,created,placement FROM jobs WHERE state IN ('queued','running')")):
            verdict = self._job_verdict(db, job, json.loads(job["spec"]), now)
            if verdict is None:
                continue
            state, reason, cause = verdict
            raw = self._terminal_result(db, job["id"], reason)
            if job["state"] == "running":
                db.execute("UPDATE attempts SET state='cleanup',result=COALESCE(result,?) WHERE job=? AND state='running'",
                           (raw, job["id"]))
                db.execute("UPDATE workers SET ready=0 WHERE id IN "
                           "(SELECT worker FROM attempts WHERE job=? AND state='cleanup')", (job["id"],))
            db.execute("UPDATE github_remote_jobs SET state=CASE WHEN state='queued' THEN 'terminal' "
                       "ELSE 'cancel_requested' END,reason=?,updated=? WHERE job=? AND state!='terminal'",
                       (reason, now, job['id']))
            db.execute("UPDATE jobs SET state=?,reason=?,result=?,cause=?,updated=? "
                       "WHERE id=? AND state IN ('queued','running')",
                       (state, reason, raw, encode(cause, causes.CAUSE_BYTES), now, job["id"]))
        for a in list(db.execute("SELECT * FROM attempts WHERE state='running' AND expires<=?", (now,))):
            self._abandon(db, a, now, "execution lease expired")

    def _contract(self, db, spec):
        """The progress contract that governs a job's handler: the operator's `attempt_progress.handlers`
        entry over the one the handler release declared at enrolment. {} when neither exists."""
        handler = spec.get("handler")
        contract = {}
        digest = (spec.get("handler_release") or {}).get("release_digest")
        if digest:
            row = db.execute("SELECT manifest FROM handler_releases WHERE release_digest=?", (digest,)).fetchone()
            if row:
                contract.update(json.loads(row["manifest"]).get("progress_contract") or {})
        contract.update(self.progress_policy["handlers"].get(handler, {}))
        return contract

    def _progress_limit(self, db, spec):
        """(seconds, source, mode) of the silence limit for a job, or None. `source` is `spec` for the
        submitter's progress_deadline_seconds and `contract` for the handler's max_silence_seconds.
        A spec limit keeps today's behaviour (enforce) unless policy says report; a contract-derived
        limit only reports unless an operator flips that handler to enforce."""
        contract = self._contract(db, spec)
        override = contract.get("deadline_mode")
        if spec.get("progress_deadline_seconds") is not None:
            return (spec["progress_deadline_seconds"], "spec",
                    override or self.progress_policy["deadline_mode"])
        if contract.get("max_silence_seconds") is not None:
            return contract["max_silence_seconds"], "contract", override or "report"
        return None

    def _progress_verdict(self, db, job, spec, now):
        """The read-side stall verdict of a running job. Never changes state: in `report` mode this is
        all that happens; in `enforce` mode the same limit fails the job (see _job_verdict)."""
        if job["state"] != "running":
            return None
        limit = self._progress_limit(db, spec)
        if limit is None:
            return None
        attempt = db.execute("SELECT created,progress_changed,activity_at FROM attempts WHERE job=? AND state='running' "
                             "ORDER BY fence DESC LIMIT 1", (job["id"],)).fetchone()
        if attempt is None:
            return None
        quiet = now - (attempt["progress_changed"] or attempt["created"])
        verdict = dict(state="overdue" if quiet > limit[0] else "ok", mode=limit[2], source=limit[1],
                       limit_seconds=limit[0], quiet_seconds=round(quiet, 1))
        if attempt["activity_at"] is not None:
            verdict["activity_quiet_seconds"] = round(now - attempt["activity_at"], 1)
        return verdict

    def attempt_wall_clock(self, spec):
        """(seconds, source) of the wall-clock bound on one attempt of this job: the authority's bound for its
        handler (global or a named exception), lowered by the submitter's own `max_attempt_seconds`."""
        seconds, source = self.limits.attempt_ceiling(spec.get("handler"))
        asked = spec.get("max_attempt_seconds")
        if asked is not None and asked < seconds:
            return asked, "submitter"
        return seconds, source

    def _wall_clock_verdict(self, db, job, spec, now):
        """The authority-wide wall-clock bounds (Limits.max_attempt_seconds, max_queue_age_seconds).

        They exist because shared capacity is not the owner's to hold indefinitely: a job that outlives them
        is too large or stuck, and the fix is the owner's (split it), so both fail with a cause that says
        `after_change`, never a silent retry. Unlike the opt-in `max_queue_seconds`, the queue bound
        counts a job that already had attempts: a job requeued after infrastructure failures ages too."""
        if job["state"] == "running":
            attempt = db.execute("SELECT created FROM attempts WHERE job=? AND state='running' "
                                 "ORDER BY fence DESC LIMIT 1", (job["id"],)).fetchone()
            if attempt is None:
                return None
            limit, source = self.attempt_wall_clock(spec)
            elapsed = now - attempt["created"]
            if elapsed <= limit:
                return None
            return "failed", (f"attempt ran {elapsed:.0f}s, over the {source} wall-clock bound of {limit:g}s "
                              "(max_attempt_seconds): split the work into smaller jobs"), causes.make(
                "attempt_wall_clock_exceeded", {"limit_seconds": limit, "elapsed_seconds": round(elapsed),
                                                "source": source, "handler": spec.get("handler"),
                                                "guidance": "split the job; capacity is shared"})
        if job["state"] == "queued":
            limit = self.limits.max_queue_age_seconds
            waited = now - job["created"]
            if waited <= limit:
                return None
            attempts = db.execute("SELECT count(*) FROM attempts WHERE job=?", (job["id"],)).fetchone()[0]
            placement = json.loads(job["placement"]) if job["placement"] else None
            return "expired", (f"queued {waited:.0f}s, over the {limit:g}s authority queue bound "
                               "(max_queue_age_seconds)"), causes.make(
                "queue_age_exceeded", {"limit_seconds": limit, "waited_seconds": round(waited),
                                       "attempts": attempts, "handler": spec.get("handler"),
                                       "last_placement": placement and {
                                           "blockers": placement.get("blockers", [])[:4],
                                           "since": placement.get("since")}})
        return None

    def _job_verdict(self, db, job, spec, now):
        """(terminal state, reason, cause) when a queued or running job's own clock has run out, else None.

        Three clocks: the absolute `deadline`, and two that exist only when the submitter opts in
        (`max_queue_seconds`, `progress_deadline_seconds`): Livestack imposes no wait or stall policy."""
        deadline = spec.get("deadline")
        if deadline is not None:
            reason = "execution deadline expired"
            if deadline <= now:
                return "expired", reason, causes.make("deadline_expired", {"deadline": deadline})
            estimate = spec["estimate_seconds"]
            if job["state"] == "queued" and deadline - now < estimate:
                return "expired", ("estimated execution cannot fit remaining deadline "
                                   f"({max(0, deadline-now):.0f}s < {estimate:.0f}s)"), \
                    causes.make("deadline_expired", {"deadline": deadline, "estimate_seconds": estimate})
        wall = self._wall_clock_verdict(db, job, spec, now)
        if wall is not None:
            return wall
        queue_limit = spec.get("max_queue_seconds")
        if (queue_limit is not None and job["state"] == "queued" and now - job["created"] > queue_limit and
                not db.execute("SELECT 1 FROM attempts WHERE job=? LIMIT 1", (job["id"],)).fetchone()):
            placement = json.loads(job["placement"]) if job["placement"] else None
            return "expired", f"queue wait exceeded max_queue_seconds ({queue_limit:g}s)", causes.make(
                "unplaceable", {"max_queue_seconds": queue_limit, "waited_seconds": round(now - job["created"]),
                                "last_placement": placement and {"blockers": placement.get("blockers", [])[:4],
                                                                 "since": placement.get("since")}})
        limit = self._progress_limit(db, spec) if job["state"] == "running" else None
        if limit is not None and limit[2] == "enforce":
            stall_limit = limit[0]
            attempt = db.execute("SELECT created,progress_changed FROM attempts WHERE job=? AND state='running' "
                                 "ORDER BY fence DESC LIMIT 1", (job["id"],)).fetchone()
            if attempt is not None:
                quiet = now - (attempt["progress_changed"] or attempt["created"])
                if quiet > stall_limit:
                    key = "progress_deadline_seconds" if limit[1] == "spec" else "max_silence_seconds"
                    return "failed", f"no progress for {quiet:.0f}s ({key} {stall_limit:g})", \
                        causes.make("stalled_no_progress", {"progress_deadline_seconds": stall_limit,
                                                            "quiet_seconds": round(quiet)})
        return None

    retention_tiers = None  # retention_tiers.RetentionTiers, installed by the service; None = flat window

    def _job_window(self, state):
        flat = self.limits.terminal_seconds
        return flat if self.retention_tiers is None else self.retention_tiers.job_window(state, flat)

    def _prune_candidates(self, db, now):
        """Terminal jobs a retention pass deletes: beyond the count bound, or older than the window of
        their outcome tier. A tier with no window (flat window unset) deletes nothing by age.
        A `retain` job outlives its outcome tier and the count bound, and goes only past
        `retention_tiers.jobs.retained_seconds`, when that is set."""
        kept = self.retention_tiers.retained_window() if self.retention_tiers is not None else None
        rows = db.execute("SELECT id,state,updated,retain FROM jobs WHERE state IN ('succeeded','failed','cancelled','expired') "
                          "AND NOT EXISTS (SELECT 1 FROM attempts WHERE job=jobs.id AND state IN ('running','cleanup')) "
                          "AND NOT EXISTS (SELECT 1 FROM github_remote_jobs WHERE job=jobs.id "
                          "AND state NOT IN ('terminal','refused')) "
                          "ORDER BY updated DESC").fetchall()
        doomed = []
        for index, row in enumerate(rows):
            if row["retain"]:
                if kept is not None and now-row["updated"] > kept:
                    doomed.append(row)
                continue
            window = self._job_window(row["state"])
            if window is not None and (
                    index >= self.limits.terminal_jobs or now-row["updated"] > window):
                doomed.append(row)
        return doomed

    @staticmethod
    def _prune_forgotten(db):
        """Forgotten registrations (claims.forget): a report since the forget un-forgets it; otherwise the
        row goes once no attempt references it (attempts.worker is a foreign key). Runs after the job
        prune, whose cascade removes the attempts that held it."""
        db.execute('DELETE FROM forgotten_workers WHERE NOT EXISTS (SELECT 1 FROM workers w '
                   'WHERE w.id=forgotten_workers.worker AND w.seen<=forgotten_workers.seen)')
        gone = [r[0] for r in db.execute(
            'SELECT f.worker FROM forgotten_workers f WHERE NOT EXISTS '
            '(SELECT 1 FROM attempts a WHERE a.worker=f.worker)')]
        if gone:
            marks = ','.join('?' * len(gone))
            db.execute(f'DELETE FROM worker_claims WHERE worker IN ({marks})', gone)
            db.execute(f'DELETE FROM workers WHERE id IN ({marks})', gone)
            db.execute(f'DELETE FROM forgotten_workers WHERE worker IN ({marks})', gone)

    def _prune(self, db, now):
        db.execute('DELETE FROM shared_jobs WHERE expires<=?', (now,))
        db.execute('DELETE FROM shared_objects WHERE expires<=?', (now,))
        db.execute('DELETE FROM local_artifacts WHERE expires<=?', (now,))
        db.execute('DELETE FROM build_history WHERE at<?', (now-build_delivery.HISTORY_AGE,))
        if self.limits.terminal_seconds is None and self.retention_tiers is None:
            self._prune_forgotten(db)
            return  # Missing destructive window fails closed; submission still enforces a hard cap.
        for row in self._prune_candidates(db, now):
            db.execute("DELETE FROM jobs WHERE id=?", (row["id"],))
        # Rows whose parent was deleted on a connection without foreign keys (a manual SQL session) are
        # never reached by the cascade, and their artifact digests would pin objects forever.
        db.execute("DELETE FROM attempts WHERE state NOT IN ('running','cleanup') "
                   "AND NOT EXISTS (SELECT 1 FROM jobs WHERE jobs.id=attempts.job)")
        if self.limits.terminal_seconds is not None:
            db.execute("DELETE FROM scopes WHERE state='closed' AND updated<? AND NOT EXISTS "
                       "(SELECT 1 FROM jobs WHERE jobs.owner=scopes.owner AND jobs.scope=scopes.key)",
                       (now - self.limits.terminal_seconds,))
        self._prune_forgotten(db)

    def retention_plan(self):
        """Dry run of the job part of a retention pass: counts per outcome. Deletes nothing."""
        with self.transaction() as db:
            doomed = self._prune_candidates(db, self.clock())
        counts = {}
        for row in doomed:
            counts[row["state"]] = counts.get(row["state"], 0) + 1
        tiers = self.retention_tiers
        return dict(jobs=dict(would_delete=len(doomed), by_state=counts,
                              windows_seconds={s: self._job_window(s) for s in ("succeeded", "failed", "cancelled", "expired")},
                              tiered=tiers is not None and bool(tiers.jobs)))

    def sweep(self):
        with self.transaction() as db:
            now = self.clock()
            self._expire(db, now)
            self._expire_environments(db, now)
            self._prune(db, now)
            db.execute("UPDATE github_remote_jobs SET state='terminal',updated=? WHERE state IN ('running','cancel_requested') "
                       "AND run_status='completed' AND NOT EXISTS "
                       "(SELECT 1 FROM attempts a WHERE a.job=github_remote_jobs.job AND a.state IN ('running','cleanup'))",
                       (self.clock(),))
        with closing(self.connect()) as db:
            db.execute("PRAGMA wal_checkpoint(PASSIVE)")
