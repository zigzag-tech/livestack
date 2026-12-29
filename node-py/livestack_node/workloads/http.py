"""Authenticated HTTP control plane for durable workloads.

No session-bound jobs and no exception-to-local-execution fallback. All routes
use a configured principal; worker identity comes from the credential, not JSON.
"""
from __future__ import annotations

from dataclasses import dataclass
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import threading
from urllib.parse import parse_qs, urlparse

from .model import WorkloadError, encode, name
from . import claims, host_health, reload_status, rollout, roster, rollout_routes, provenance, worker_release_routes
from .blobs import BlobStore
from .job_changes import job_changes
from .handler_registry import HandlerReleaseRegistry
from .handler_release import MAX_MANIFEST_BYTES
from .object_routes import route_object
from .result_manifest import workload_result_manifest
from .upload_grants import UploadGrants, route_upload_grant, route_upload_grant_owner
from .network import BoundedRequests
from ..identity_facts import IdentitySnapshotPublisher, valid_identity

from ..fleet_auth import AuthError, Principal as FleetPrincipal, resolve_owner

MAX_HANDLER_STAGE_REQUEST_BYTES = MAX_MANIFEST_BYTES + 64 * 1024


@dataclass(frozen=True)
class Principal:
    id: str
    token: str
    role: str
    handlers: tuple[str, ...] = ()
    worker: str | None = None
    host: str | None = None
    # Owners this caller may name in labels.owner, by prefix (the same word
    # fleet_auth.Principal uses). None: a fixed principal whose jobs are owned
    # by itself; it may not set labels.owner at all.
    delegate_prefix: str | None = None
    # Per-principal cap on concurrently running attempts (J.3).
    max_running: int | None = None
    on_cap: str = "queue"  # "queue" (default) | "refuse"
    claim_enabled: bool = True  # operator drain; existing attempts retain access
    remote_job: str | None = None
    remote_provider: str | None = None
    remote_run_id: str | None = None
    remote_boot: str | None = None
    # May mint one-object upload grants into its OWN object namespace
    # (workloads/upload_grants.py). Default off; callers/admins only.
    upload_grants: bool = False
    # Origin placed in the upload_url of grants THIS principal mints, for a holder that reaches the authority
    # by another address (e.g. a public relay). Unset: the server's public_base_url, else the request Host.
    upload_base_url: str | None = None
    # Explicit operator-owned join to the Benchday host identity graph.
    benchday_host_id: str | None = None
    # Operator-owned opt-in; ordinary callers cannot assert source identities.
    provenance_kinds: tuple[str, ...] = ()

    def __post_init__(self):
        name(self.id, "principal")
        object.__setattr__(self, 'provenance_kinds', provenance.kinds(self.provenance_kinds, self.role))
        if len(self.token) < 32 or self.role not in ('caller', 'worker', 'admin', 'rollout', 'job_reader'):
            raise ValueError('principal requires a strong token and a known role')
        if self.role == 'job_reader':
            if (len(self.id) > 128 or self.handlers or self.worker is not None or self.host is not None or
                    self.delegate_prefix is not None or self.max_running is not None or
                    self.on_cap != 'queue' or self.claim_enabled is not True or
                    any(value is not None for value in
                        (self.remote_job, self.remote_provider, self.remote_run_id, self.remote_boot)) or
                    self.upload_grants or self.upload_base_url is not None or
                    self.benchday_host_id is not None):
                raise ValueError('job_reader principals must be fixed-owner and carry no other privileges')
        elif self.role == 'worker':
            name(self.worker, 'worker')
            name(self.host, 'host')
            if self.benchday_host_id is not None:
                name(self.benchday_host_id, 'benchday host')
            if self.remote_job is not None:
                if (self.remote_provider is None or self.remote_run_id is None or self.remote_boot is None or
                        not isinstance(self.remote_job, str) or len(self.remote_job) != 32 or
                        any(c not in '0123456789abcdef' for c in self.remote_job) or
                        not isinstance(self.remote_run_id, str) or not self.remote_run_id.isdigit()):
                    raise ValueError('remote worker principal must be bound to one job and run')
                name(self.remote_provider, 'remote provider')
                name(self.remote_boot, 'remote worker boot')
        elif self.benchday_host_id is not None:
            raise ValueError('only a worker principal may carry a Benchday host mapping')
        elif any(value is not None for value in (self.remote_job,self.remote_provider,self.remote_run_id,self.remote_boot)):
            raise ValueError('only a remote worker may carry a remote binding')
        elif not self.handlers and self.role != 'rollout':
            raise ValueError('caller/admin must declare allowed handlers')
        if type(self.upload_grants) is not bool or self.upload_grants and self.role == 'worker':
            raise ValueError('upload_grants must be boolean and is for caller/admin principals only')
        if self.upload_base_url is not None:
            from urllib.parse import urlparse
            parsed = urlparse(self.upload_base_url) if isinstance(self.upload_base_url, str) else None
            if (not self.upload_grants or parsed is None or parsed.scheme not in ('http', 'https') or not parsed.hostname or
                    parsed.path not in ('', '/') or parsed.params or parsed.query or parsed.fragment or parsed.username or parsed.password):
                raise ValueError('upload_base_url must be an http(s) origin and requires upload_grants')
            object.__setattr__(self, 'upload_base_url', self.upload_base_url.rstrip('/'))
        if self.delegate_prefix is not None and self.delegate_prefix:
            name(self.delegate_prefix, "delegate_prefix")
        if (isinstance(self.max_running, bool) or self.max_running is not None
                and (not isinstance(self.max_running, int) or self.max_running < 1)):
            raise ValueError('max_running must be a positive integer or None')
        if self.on_cap not in ('queue', 'refuse'):
            raise ValueError('on_cap must be "queue" or "refuse"')
        if type(self.claim_enabled) is not bool or self.role != 'worker' and not self.claim_enabled:
            raise ValueError('claim_enabled must be boolean and only workers may disable claims')


def check_grant_origins(principals, public_base_url):
    """A server-wide `public_base_url` rewrites EVERY grant-minting principal's upload_url. With more than one such
    principal that silently breaks any consumer that validates the URL against the authority's own address (benchday's
    source publisher did, 2026-10-06), so it is refused by name: give each principal that needs a public address its own
    `upload_base_url` and leave the global unset."""
    minting = [p for p in principals if getattr(p, 'upload_grants', False)]
    if public_base_url and len(minting) > 1:
        raise ValueError('public_base_url applies to every grant-minting principal ('
                         + ', '.join(sorted(p.id for p in minting))
                         + '); remove it and set upload_base_url on the principal that needs a public address')


def check_principals(principals):
    """The rules for a principal set, shared by startup and reload."""
    if not principals or len(principals) > 128:
        raise ValueError('configure 1..128 workload principals')
    if len({p.token for p in principals}) != len(principals):
        raise ValueError('principal tokens must be unique')


def binding_changes(old, new):
    """Ids present in both sets whose identity differs (role, worker, host).

    Those are refused on reload: a worker's id/host key its registered state
    and host budgets, and a caller cannot become a worker under the same id
    without orphaning what it owns. Remove the id and add a new one instead."""
    before = {p.id: (p.role, p.worker, p.host, p.benchday_host_id) for p in old}
    return sorted(p.id for p in new
                  if p.id in before and before[p.id] !=
                  (p.role, p.worker, p.host, p.benchday_host_id))


class WorkloadServer(BoundedRequests, ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, address, store, principals, *, blobs=None, artifact_mirror=None, github_remote=None,
                 handler_release_policy=None, public_base_url=None,
                 identity_authority_id=None, worker_releases_max_bundles=None):
        check_principals(principals)
        self.configure_connections()
        self.store = store
        self.blobs = blobs or BlobStore(store, __import__("pathlib").Path(store.path).parent/"objects")
        self.handler_registry = HandlerReleaseRegistry(store, self.blobs, handler_release_policy)
        store.handler_registry = self.handler_registry
        self.upload_grants = UploadGrants(self.blobs)
        self.public_base_url = public_base_url
        self.worker_releases_max_bundles = worker_releases_max_bundles
        self.artifact_mirror = artifact_mirror
        self.identity_publisher = (
            IdentitySnapshotPublisher("livestack", identity_authority_id)
            if valid_identity(identity_authority_id, max_bytes=220) else None
        )
        self.github_remote = github_remote
        self._principals_lock = threading.Lock()
        self.principals = tuple(principals)
        self.claims = claims.Claims(store, claims.ActionLedger(
            __import__('pathlib').Path(store.path).parent/'rollout-actions.jsonl', clock=store.clock))
        self.rollout = rollout.RolloutState(store, self.claims.ledger)
        self.host_health = host_health.HostHealth(store, self.claims.ledger)
        self.reload_status = reload_status.ReloadStatus()
        # The store enforces per-principal caps in placement and submission.
        store.bind_principals(self.principals)
        super().__init__(address, Handler)
        if self.github_remote is not None:
            self.github_remote.start(store)

    def server_close(self):
        if self.github_remote is not None:
            self.github_remote.close()
        super().server_close()

    def replace_principals(self, principals):
        """Swap the whole principal set atomically, without a restart.

        Requests read `self.principals` once (one reference), so a request
        already authenticated keeps the set it started with and none can see a
        mix of old and new. Raises ValueError, applying nothing, when the new
        set breaks the startup rules or changes an existing id's binding.
        Counters and job state live in the store's database, not in the
        principal, so unchanged principals lose nothing. In-flight attempts of
        a removed principal are not touched: they end through the lease."""
        principals = tuple(principals)
        check_principals(principals)
        with self._principals_lock:
            changed = binding_changes(self.principals, principals)
            if changed:
                raise ValueError('principal_binding_changed: role/worker/host/benchday_host_id of '
                                 + ', '.join(changed) + ' cannot change; remove and add a new id')
            self.store.bind_principals(principals)  # caps first: new ids are never uncapped
            self.principals = principals

    def identity_facts(self):
        """Read-only full cut for current principal-mapped workers."""
        if self.identity_publisher is None:
            raise WorkloadError("identity_authority_not_configured", 503)
        now_s = self.store.clock()
        now_ms = int(now_s * 1000)
        ttl_ms = min(
            int(self.store.limits.fresh_seconds * 1000),
            self.identity_publisher.ttl_ms,
        )
        rows = self.store.identity_workers()
        with self._principals_lock:
            principals = self.principals
        by_worker = {}
        ambiguous = set()
        for principal in principals:
            if principal.role != "worker":
                continue
            worker_id = principal.worker
            if worker_id in by_worker:
                if by_worker[worker_id].benchday_host_id != principal.benchday_host_id:
                    ambiguous.add(worker_id)
            else:
                by_worker[worker_id] = principal
        relations = []
        fresh_count = 0
        unmapped_count = 0
        stale_count = 0
        for row in rows:
            age_ms = max(0, now_ms - int(row["seen"] * 1000))
            if age_ms > ttl_ms:
                stale_count += 1
                continue
            fresh_count += 1
            principal = by_worker.get(row["id"])
            if principal is None or row["id"] in ambiguous or not principal.benchday_host_id:
                unmapped_count += 1
                continue
            relations.append({
                "resource_namespace": "livestack:worker",
                "resource_id": row["id"],
                "host_id": principal.benchday_host_id,
                "observed_at_ms": int(row["seen"] * 1000),
                "ttl_ms": ttl_ms,
            })
        cut = self.identity_publisher.snapshot(relations, now_ms=now_ms)
        cut["source_state"] = {
            "status": "ok",
            "registered_workers": len(rows),
            "fresh_workers": fresh_count,
            "published": len(relations),
            "unmapped": unmapped_count,
            "stale": stale_count,
        }
        return cut

    def connection_bound(self):
        """Each worker holds up to two kept-alive control connections (main and
        lease); the base share stays free for object/CAS transfers, verifier
        and caller requests. Idle kept connections are evicted at the bound
        (network.BoundedRequests), so they cannot starve those requests.
        Ceiling: 32 + 2*128 principals = 288."""
        workers = sum(p.role == 'worker' for p in self.principals)
        return self.max_connections + 2*workers

    def service_actions(self):
        # Called periodically even with no traffic: dead clients never leave
        # expiry/retention dependent on the next user making a request.
        import time
        now = time.monotonic()
        if now - getattr(self, '_last_sweep', 0) >= 30:
            self.store.sweep()
            try:
                self.claims.expire()
            except Exception:
                logging.exception('claim_expiry_failed')  # must never stop the sweep or the serve loop
            self.blobs.prune()
            self.upload_grants.sweep()
            handler_gc = self.handler_registry.collect()
            logging.info('handler_release_gc: %s', encode(handler_gc, 4096))
            self._last_sweep = now


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def setup(self):
        super().setup()
        # Also the idle bound of a kept-alive connection: no next request
        # within 15 s and handle_one_request's timeout path closes it.
        self.connection.settimeout(15)

    def handle_one_request(self):
        # Between requests a kept-alive connection is idle and may be evicted
        # at the connection bound; parse_request marks it busy again.
        if getattr(self, '_served', False):
            self.server.mark_idle(self.request)
            if self.server.close_if_evicted(self.request):
                self.close_connection = True
                return
        self._served = True
        super().handle_one_request()

    def parse_request(self):
        if self.server.mark_busy(self.request):
            # Claimed for eviction at the connection bound while idle: close from
            # this handler thread without reading or executing the new request.
            self.close_connection = True
            return False
        # A request may leave its connection open only once its body has been
        # read in full (body()); until then unread bytes could be taken for the
        # next request line.
        self._body_consumed = False
        ok = super().parse_request()
        if ok and self.headers.get('Content-Length', '0') == '0' and not self.headers.get('Transfer-Encoding'):
            self._body_consumed = True
        return ok

    def log_message(self, fmt, *args):
        # Do not log authorization headers, body content or query parameters.
        # A connection that times out before its first request line (an idle
        # kept-alive one included) is logged with no command or path parsed;
        # raising here turned each into an AttributeError traceback.
        logging.info('workloads %s %s', getattr(self, 'command', None) or '-',
                     urlparse(getattr(self, 'path', None) or '').path or '-')

    def principal(self):
        header = self.headers.get('Authorization', '')
        token = header[7:] if header.startswith('Bearer ') else ''
        for principal in self.server.principals:
            if hmac.compare_digest(token.encode(), principal.token.encode()):
                return principal
        if self.server.github_remote is not None:
            principal = self.server.github_remote.principal_for_token(token)
            if principal is not None:
                return principal
        raise WorkloadError('authentication required', 401)

    def body(self):
        if self.headers.get('Transfer-Encoding'):
            raise WorkloadError('transfer encoding is not supported')
        try:
            length = int(self.headers.get('Content-Length', '-1'))
        except ValueError:
            raise WorkloadError('invalid content length')
        stage_manifest_limit = MAX_HANDLER_STAGE_REQUEST_BYTES if \
            urlparse(self.path).path.endswith('/handler-releases/stage') else 0
        if length < 0 or length > max(self.server.store.limits.record_bytes, stage_manifest_limit):
            raise WorkloadError('request byte limit exceeded', 413)
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise WorkloadError('incomplete request')
            self._body_consumed = True
            result = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise WorkloadError('invalid JSON') from exc
        if not isinstance(result, dict):
            raise WorkloadError('request must be an object')
        return result

    def respond(self, status, value):
        raw = encode(value, 8*1024*1024).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', 'no-store')
        # Control requests keep the connection (openspec/changes/
        # worker-control-keepalive); a partly read request never does.
        # close_connection is already True when the client asked to close.
        if self.close_connection or not self._body_consumed:
            self.send_header('Connection', 'close')
            self.close_connection = True
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.dispatch('GET')

    def do_POST(self):
        self.dispatch('POST')

    def do_PUT(self):
        self.dispatch('PUT')

    def dispatch(self, method):
        try:
            parts = urlparse(self.path).path.strip('/').split('/')
            if parts[:2] != ['v1', 'workloads']:
                raise WorkloadError('route not found', 404)
            if parts[2:] == ['github', 'bootstrap'] and method == 'POST':
                if self.server.github_remote is None:
                    raise WorkloadError('GitHub remote execution is not configured', 404)
                self.respond(200, self.server.github_remote.bootstrap(self.body()))
                return
            receipt = route_upload_grant(self, method, parts[2:])
            if receipt is not None:
                self.respond(200, receipt)
                return
            principal = self.principal()
            if principal.role == 'job_reader' and not (method == 'GET' and parts[2:] == ['jobs', 'changes']):
                raise WorkloadError('job_reader principal may only read incremental job changes', 403)
            handled, grant_result = route_upload_grant_owner(self, principal, method, parts[2:])
            if handled:
                self.respond(200, grant_result)
                return
            if route_object(self, principal, method, parts[2:]):
                return
            if worker_release_routes.route(self, principal, method, parts[2:]):
                return
            body = self.body() if method == 'POST' else {}
            result = self.route(principal, method, parts[2:], body)
            self.respond(200, result)
        except WorkloadError as exc:
            self.respond(exc.status, {'error': str(exc)})
        except (KeyError, TypeError, ValueError) as exc:
            self.respond(400, {'error': 'invalid request fields'})
        except Exception:
            logging.exception('workload request failed')
            self.respond(503, {'error': 'workload authority unavailable; no execution grant'})

    def _authorized_labels(self, principal, body):
        """labels.owner is reserved: it must sit inside the caller's
        delegate_prefix, refused exactly as /fleet/admit refuses an owner
        outside a delegating principal's prefix."""
        tags = body.get('labels', {})
        if not isinstance(tags, dict):
            raise WorkloadError('invalid labels')
        owner = tags.get('owner')
        if owner is None:
            return
        if not isinstance(owner, str):
            return  # model.submission's labels validation refuses it with 400
        if principal.delegate_prefix is None:
            raise WorkloadError(
                f"'{principal.id}' has no delegate_prefix and cannot set labels.owner", 403)
        try:
            resolve_owner(FleetPrincipal(name=principal.id,
                                         delegate_prefix=principal.delegate_prefix), owner)
        except AuthError as error:
            raise WorkloadError(error.detail, error.status) from error

    def route(self, principal, method, parts, body):
        store = self.server.store
        if parts == ['jobs', 'changes'] and method == 'GET':
            producer = principal.role in ('caller', 'admin') and bool(principal.provenance_kinds)
            if principal.role != 'job_reader' and not producer:
                raise WorkloadError('job changes require a job_reader principal', 403)
            query = parse_qs(urlparse(self.path).query, keep_blank_values=True,
                             strict_parsing=True, max_num_fields=5 if producer else 4)
            allowed = {'updated_since', 'after_job_id', 'limit', 'source_turn_id'}
            if producer:
                allowed.add('owner')
                if 'source_turn_id' not in query:
                    raise WorkloadError('provenance_exact_turn_required', 403)
            unknown = set(query) - allowed
            if (unknown or any(len(values) != 1 for values in query.values()) or
                    'after_job_id' in query and 'updated_since' not in query):
                raise WorkloadError('invalid job-changes query')

            def number(key, default):
                if key not in query:
                    return default
                raw = query[key][0]
                if not raw.isascii() or not raw.isdigit() or len(raw) > 19:
                    raise WorkloadError(f'{key} must be a bounded non-negative integer')
                value = int(raw)
                if value > 2**63 - 1:
                    raise WorkloadError(f'{key} must be a bounded non-negative integer')
                return value

            return job_changes(
                store,
                updated_since=number('updated_since', 0),
                after_job_id=query.get('after_job_id', [None])[0],
                inclusive='after_job_id' not in query,
                owner=provenance.read_owner(principal, query.get('owner', [None])[0]) if producer else principal.id,
                limit=number('limit', 256),
                with_cursor=True,
                bounded=True,
                source_turn_id=query.get('source_turn_id', [None])[0],
                submitted_by=principal.id if producer else None,
                source_kinds=principal.provenance_kinds if producer else None,
            )
        if parts == ['status'] and method == 'GET':
            if principal.role != 'admin':
                raise WorkloadError('authority status requires an admin principal', 403)
            return dict(store.status(), storage=self.server.blobs.status())
        if parts == ['job-changes'] and method == 'GET':
            if principal.role != 'admin':
                raise WorkloadError('job changes require an admin principal', 403)
            query = parse_qs(urlparse(self.path).query, keep_blank_values=True)
            unknown = set(query) - {'updated_since', 'owner', 'limit'}
            if unknown or any(len(values) != 1 for values in query.values()):
                raise WorkloadError('invalid job-changes query')
            def number(key, default):
                if key not in query:
                    return default
                try:
                    return int(query[key][0])
                except ValueError:
                    raise WorkloadError(f'{key} must be an integer')
            return job_changes(store, updated_since=number('updated_since', 0),
                               owner=query['owner'][0] if 'owner' in query else None,
                               limit=number('limit', 256))
        if parts == ['retention', 'plan'] and method == 'GET':
            if principal.role != 'admin':
                raise WorkloadError('retention plan requires an admin principal', 403)
            return dict(self.server.store.retention_plan(), **self.server.blobs.retention_plan())
        handled, answer = rollout_routes.route(self.server, principal, method, parts, body)
        if handled:
            return answer
        if parts == ['handler-releases', 'status'] and method == 'GET':
            if principal.role != 'admin':
                raise WorkloadError('handler release administration requires an admin principal', 403)
            return self.server.handler_registry.status()
        if parts == ['handler-releases', 'stage'] and method == 'POST':
            if principal.role != 'admin':
                self.server.handler_registry.record_refusal(principal.id, body, 'authorization')
                raise WorkloadError('handler release staging requires an admin principal', 403)
            return self.server.handler_registry.stage(principal.id, body)
        if parts in (['handler-releases', 'activate'], ['handler-releases', 'rollback']) and method == 'POST':
            if principal.role != 'admin':
                self.server.handler_registry.record_refusal(principal.id, body, 'authorization')
                raise WorkloadError('handler release activation requires an admin principal', 403)
            return self.server.handler_registry.activate(principal.id, body,
                rollback=parts[-1] == 'rollback')
        if principal.role in ('caller', 'admin'):
            if ((parts == ['shares', 'objects'] or
                    len(parts) == 3 and parts[0] == 'jobs' and parts[2] == 'share') and method == 'POST'):
                from . import shared_access
                object_grant = parts == ['shares', 'objects']
                allowed = {'recipient', 'ttl_seconds'} | ({'digests'} if object_grant else set())
                if set(body)-allowed or 'recipient' not in body or not any(
                        p.id == body['recipient'] and p.role in ('caller', 'admin')
                        for p in self.server.principals):
                    raise WorkloadError('invalid read handoff recipient or fields')
                if object_grant:
                    return shared_access.grant_objects(store, principal.id, body['recipient'],
                        body.get('digests'), body.get('ttl_seconds', 3600))
                return shared_access.grant_job(store, principal.id, parts[1],
                    body['recipient'], body.get('ttl_seconds', 3600))
            if len(parts) == 4 and parts[0] == 'jobs' and parts[2] == 'local-artifacts' and method == 'GET':
                from .local_artifacts import read_reference
                return read_reference(store, principal.id, parts[1], parts[3])
            if parts == ['workers'] and method == 'GET':
                # Read-only roster: the fleet as this authority sees it (roster.py).
                return dict(roster.build(store, self.server.principals),
                            storage=(self.server.blobs.guard.snapshot(log=False) if self.server.blobs.guard else None))
            if parts == ['capabilities'] and method == 'GET':
                return store.capabilities(principal.id, principal.handlers)
            if len(parts) == 3 and parts[0] == 'handlers' and parts[2] == 'capacity' and method == 'GET':
                if parts[1] not in principal.handlers:
                    raise WorkloadError('handler is not authorized', 403)
                draining = claims.draining_now(store, self.server.principals)
                return store.handler_capacity(parts[1], draining=draining)
            if len(parts) == 2 and parts[0] == 'environments' and method == 'GET':
                return store.get_environment(principal.id, parts[1])
            if parts == ['jobs']:
                if method == 'POST':
                    if body.get('handler') not in principal.handlers:
                        raise WorkloadError('handler is not authorized', 403)
                    self._authorized_labels(principal, body)
                    source = provenance.authorize(principal, body)
                    body = {key: value for key, value in body.items() if key != 'provenance'}
                    # Refuse unsupported schema/purpose before checking or
                    # touching the uploaded source objects. SDK callers also
                    # negotiate capabilities before they start an upload.
                    store.validate_submission(principal.id, body, allowed_handlers=principal.handlers)
                    with self.server.blobs.open(principal.id, body.get('input_digest')):
                        pass
                    inputs = body.get('input_objects', [])
                    if not isinstance(inputs, list) or any(not isinstance(item, dict) for item in inputs):
                        raise WorkloadError('invalid input objects')
                    for item in inputs:
                        with self.server.blobs.open(principal.id, item.get('digest')) as (_, size):
                            if size != item.get('size'):
                                raise WorkloadError('input object size mismatch')
                    return store.submit(principal.id, body, allowed_handlers=principal.handlers,
                                        provenance=source)
                return {'jobs': store.list_jobs(principal.id),
                        'principal': store.principal_status(principal.id)}
            if len(parts) == 2 and parts[0] == 'jobs' and method == 'GET':
                return store.get(principal.id, parts[1])
            if len(parts) == 3 and parts[0] == 'jobs' and parts[2] == 'result' and method == 'GET':
                job = store.get(principal.id, parts[1])
                # The stream reference hashes exactly this bounded owner-authenticated completion manifest.
                return workload_result_manifest(job)[0]
            if len(parts) == 3 and parts[0] == 'jobs' and parts[2] == 'cancel' and method == 'POST':
                return store.cancel(principal.id, parts[1])
            if len(parts) == 3 and parts[0] == 'jobs' and parts[2] == 'withdraw' and method == 'POST':
                return store.withdraw(principal.id, parts[1])
            # Work scopes. The owner is always the authenticated principal, so another principal's scope
            # is simply absent (404), never readable or closable.
            if len(parts) == 2 and parts[0] == 'scopes' and method == 'GET':
                return store.get_scope(principal.id, parts[1])
            if len(parts) == 3 and parts[0] == 'scopes' and parts[2] == 'close' and method == 'POST':
                return store.close_scope(principal.id, parts[1], (body or {}).get('reason'))
            if len(parts) == 3 and parts[0] == 'scopes' and parts[2] == 'renew' and method == 'POST':
                return store.renew_scope(principal.id, parts[1], (body or {}).get('lease_seconds'))
        if principal.role == 'worker' and method == 'POST':
            if parts == ['worker', 'local-artifacts']:
                self._remote_boot(principal, body)
                from .local_artifacts import register
                return register(store, principal.worker, body['boot'], body['attempt_id'],
                                body['fence'], body['artifact'])
            if parts == ['worker', 'status'] and principal.remote_job is not None:
                return store.remote_job_status(principal.remote_provider, principal.remote_job)
            if parts == ['worker', 'report']:
                self._remote_boot(principal, body)
                report = body['report']
                if principal.remote_provider:
                    report = self.server.github_remote.constrain_report(principal, report)
                response = store.register(principal.worker, principal.host, body['boot'], report,
                                          cleaned=body.get('cleaned', ()))
                response['handler_sync'] = self.server.handler_registry.desired(report['handlers'])
                return response
            if parts == ['worker', 'claim']:
                self._remote_boot(principal, body)
                if principal.worker in claims.draining_now(store, self.server.principals):
                    return {'assignment': None, 'reason': 'worker_draining'}
                return {'assignment': store.claim(principal.worker, body['boot'], job_id=principal.remote_job)}
            if parts == ['worker', 'heartbeat']:
                self._remote_boot(principal, body)
                return store.heartbeat(principal.worker, body['boot'], body['attempt_id'], body['fence'],
                                       progress=body.get('progress'), activity=body.get('activity'))
            if parts == ['worker', 'verify-compilation']:
                self._remote_boot(principal, body)
                return store.verify_compilation(principal.worker, body['boot'], body['attempt_id'],
                    body['fence'], input_digest=body['input_digest'], compilation_class=body['class'])
            if parts == ['worker', 'complete']:
                self._remote_boot(principal, body)
                return store.complete(principal.worker, body['boot'], body['attempt_id'], body['fence'],
                                      input_digest=body['input_digest'], outcome=body['outcome'], result=body['result'],
                                      environment_receipt=body.get('environment_receipt'),
                                      handler_result_identity=body.get('handler_result_identity'))
        raise WorkloadError('route not permitted for principal', 403)

    @staticmethod
    def _remote_boot(principal, body):
        if principal.remote_boot is not None and body.get('boot') != principal.remote_boot:
            raise WorkloadError('github_worker_boot_mismatch', 403)
