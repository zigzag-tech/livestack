"""HTTP routes for signed worker releases (`/v1/workloads/worker-releases/...`).

Hooked from `http.Handler.dispatch` BEFORE `body()` runs, so admin publish can stream a raw
tarball body with its own byte bound (like object PUT). Reads and bundle download allow
`worker`, `admin`, `rollout` and `caller` principals; publish is `admin` only; `worker-status`
lets a worker principal read ONLY its own status row (for idle check and post-restart health).
"""
from __future__ import annotations

import json
import logging
import os
import time
from urllib.parse import parse_qs, urlparse

from .model import WorkloadError, name
from .worker_releases import ALG, MAX_BUNDLE_BYTES, COMMIT_RE, RELEASE_NAME_RE, get_store

ALLOWED_ROLES = ('worker', 'admin', 'rollout', 'caller')
BUNDLE_UPLOAD_TIMEOUT_SECONDS = 600


def _send_bundle(handler, path, sha256):
    size = path.stat().st_size
    handler.send_response(200)
    handler.send_header('Content-Type', 'application/gzip')
    handler.send_header('Content-Length', str(size))
    handler.send_header('ETag', '"' + sha256 + '"')
    handler.send_header('Cache-Control', 'no-store')
    handler.send_header('Connection', 'close')
    handler._body_consumed = True
    handler.close_connection = True
    try:
        handler.end_headers()
        with open(path, 'rb') as stream:
            remaining = size
            while remaining:
                chunk = stream.read(min(16 * 1024, remaining))
                if not chunk:
                    break
                handler.wfile.write(chunk)
                remaining -= len(chunk)
    except OSError as exc:
        logging.info('worker release bundle stream closed early: %s', type(exc).__name__)


def _worker_status(server, principal, handler):
    query = parse_qs(urlparse(handler.path).query, keep_blank_values=True, max_num_fields=4)
    if set(query) - {'worker'} or any(len(v) != 1 for v in query.values()):
        raise WorkloadError('invalid worker-status query', 400)
    requested = query.get('worker', [None])[0]
    if principal.role == 'worker':
        if requested is not None and requested != principal.worker:
            raise WorkloadError('worker principals may only read their own worker-status', 403)
        worker_id = principal.worker
    else:
        if requested is None:
            raise WorkloadError('worker-status requires a worker query parameter', 400)
        worker_id = name(requested, 'worker')
    store = server.store
    now = store.clock()
    fresh = store.limits.fresh_seconds
    with store.transaction() as db:
        row = db.execute('SELECT id, boot, seen, ready, report FROM workers WHERE id=?', (worker_id,)).fetchone()
        running = db.execute("SELECT count(*) FROM attempts WHERE worker=? AND state='running'", (worker_id,)).fetchone()[0]
    if row is None:
        return dict(worker=worker_id, registered=False, ready=False, connected=False, running=int(running),
                    state='offline', boot=None, seen=None, last_seen_age_s=None, labels={})
    try:
        report = json.loads(row['report'])
    except ValueError:
        report = {}
    labels = report.get('labels') if isinstance(report.get('labels'), dict) else {}
    seen = float(row['seen'])
    connected = 0 <= now - seen <= fresh
    state = 'offline' if not connected else ('running' if running else 'idle')
    return dict(worker=worker_id, registered=True, ready=bool(row['ready']), connected=connected,
                running=int(running), state=state, boot=row['boot'], seen=seen,
                last_seen_age_s=max(0.0, round(now - seen, 3)), labels=labels)


def _publish(handler, principal, method, store):
    if principal.role != 'admin':
        # Refused before reading body: Handler.respond closes the connection when _body_consumed is False.
        raise WorkloadError('worker release publish requires an admin principal', 403)
    if handler.headers.get('Transfer-Encoding'):
        raise WorkloadError('transfer encoding is not supported', 400)
    try:
        length = int(handler.headers.get('Content-Length', '-1'))
    except ValueError:
        raise WorkloadError('invalid content length', 400)
    if not 1 <= length <= MAX_BUNDLE_BYTES:
        raise WorkloadError('worker release bundle byte limit exceeded', 413)
    query = parse_qs(urlparse(handler.path).query, keep_blank_values=True, max_num_fields=4)
    if (set(query) != {'release', 'commit'} or any(len(query[k]) != 1 for k in ('release', 'commit'))):
        raise WorkloadError('publish requires exactly release and commit query parameters', 400)
    release_name, commit = query['release'][0], query['commit'][0]
    if not RELEASE_NAME_RE.fullmatch(release_name) or '..' in release_name or not COMMIT_RE.fullmatch(commit):
        raise WorkloadError('invalid release name or commit for publish', 400)
    previous_timeout = handler.connection.gettimeout()
    handler.connection.settimeout(BUNDLE_UPLOAD_TIMEOUT_SECONDS)
    tmp_path = store.dir / ('.tmp-upload-%d-%d' % (os.getpid(), time.time_ns()))
    try:
        with open(tmp_path, 'wb') as out:
            remaining = length
            while remaining > 0:
                chunk = handler.rfile.read(min(1 << 20, remaining))
                if not chunk:
                    raise WorkloadError('incomplete bundle upload body', 400)
                out.write(chunk)
                remaining -= len(chunk)
        handler._body_consumed = True
        result = store.publish_tarball(tmp_path, release_name, commit)
    finally:
        handler.connection.settimeout(previous_timeout)
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass
    handler.respond(200, dict(envelope=result['envelope'], pruned=result['pruned']))
    return True


def route(handler, principal, method, parts):
    if not parts or parts[0] != 'worker-releases':
        return False
    if principal.role not in ALLOWED_ROLES:
        raise WorkloadError('worker releases are not available to this principal role', 403)
    store = get_store(handler.server)
    if method == 'GET' and parts == ['worker-releases', 'current']:
        envelope = store.status()
        if envelope is None:
            raise WorkloadError('worker_release_not_published', 404)
        handler.respond(200, envelope)
        return True
    if method == 'GET' and parts == ['worker-releases', 'pubkey']:
        handler.respond(200, dict(alg=ALG, public_key=store.public_key_hex()))
        return True
    if method == 'GET' and parts == ['worker-releases', 'worker-status']:
        handler.respond(200, _worker_status(handler.server, principal, handler))
        return True
    if method == 'GET' and len(parts) == 3 and parts[1] == 'bundles':
        path = store.bundle_file(parts[2])
        if not path.is_file() or path.is_symlink():
            raise WorkloadError('worker release bundle not found', 404)
        _send_bundle(handler, path, parts[2])
        return True
    if parts == ['worker-releases', 'publish']:
        if method != 'POST':
            raise WorkloadError('worker release publish requires POST', 405)
        return _publish(handler, principal, method, store)
    raise WorkloadError('unknown worker release route', 404)
