"""Stream immutable inputs over the authenticated workload connection."""
import logging
import re
from .object_download import send_object

from .model import WorkloadError
from .blob_references import route_reference

OBJECT_UPLOAD_IDLE_TIMEOUT_SECONDS = 20 * 60


def attempt_owner(store, principal, headers, digest=None):
    """Workers can access only content of their CURRENT execution attempt."""
    try:
        fence = int(headers.get('X-Workload-Fence', ''))
    except ValueError:
        raise WorkloadError('attempt authorization required', 403)
    with store.transaction() as db:
        store._expire(db, store.clock())
        store._worker(db, principal.worker, headers.get('X-Workload-Boot'))
        a = db.execute("SELECT * FROM attempts WHERE id=? AND worker=? AND boot=? AND fence=? AND state='running'",
                       (headers.get('X-Workload-Attempt'), principal.worker,
                        headers.get('X-Workload-Boot'), fence)).fetchone()
        if not a:
            raise WorkloadError('attempt authorization expired', 409)
        job = store._job(db, a['job'])
        inputs = {job['spec']['input_digest'], *(item['digest'] for item in job['spec'].get('input_objects', []))}
        if digest is not None and digest not in inputs:
            raise WorkloadError('content is not an input of this attempt', 403)
        return job['owner']


def _acknowledge_verified_upload(handler, digest, result):
    # Authority bytes are durable. A slow regional mirror must never delay
    # the response or cause a client to repeat an accepted transfer.
    handler.respond(200, result)
    mirror = handler.server.artifact_mirror
    if mirror:
        blobs = handler.server.blobs
        try:
            mirror.put(digest, blobs.root/digest, blobs.max_object_bytes)
        except (WorkloadError, OSError) as error:
            logging.warning('artifact mirror unavailable for %s: %s', digest, error)


def route_object(handler, principal, method, parts):
    if route_reference(handler, principal, method, parts):
        return True
    if len(parts) == 3 and parts[0] == 'objects' and parts[2] == 'upload':
        return route_resumable_upload(handler, principal, method, parts[1])
    if len(parts) != 2 or parts[0] != 'objects':
        return False
    blobs, store = handler.server.blobs, handler.server.store
    digest = blobs.digest(parts[1])
    if method == 'GET':
        registry_archive = principal.role == 'worker' and handler.server.handler_registry.is_required_archive(digest)
        if registry_archive:
            opened = blobs.open_authority(digest)
        else:
            owner = attempt_owner(store, principal, handler.headers, digest) if principal.role == 'worker' else principal.id
            opened = blobs.open(owner, digest)
        with opened as (stream, size):
            send_object(handler, stream, size, digest)
    elif method == 'PUT':
        owner = attempt_owner(store, principal, handler.headers) if principal.role == 'worker' else principal.id
        if handler.headers.get('Transfer-Encoding'):
            raise WorkloadError('transfer encoding is not supported')
        try:
            size = int(handler.headers.get('Content-Length', '-1'))
        except ValueError:
            raise WorkloadError('invalid content length')
        # Handler.setup() uses a short timeout to evict idle keep-alive
        # connections. That timeout also applies while this request body is
        # being streamed; large, valid source archives can take longer than 15
        # seconds between reads on a loaded host. Match the bounded publisher
        # transfer window for the body only, then restore the keep-alive bound.
        previous_timeout = handler.connection.gettimeout()
        handler.connection.settimeout(OBJECT_UPLOAD_IDLE_TIMEOUT_SECONDS)
        try:
            result = blobs.put(owner, digest, size, handler.rfile)
        finally:
            handler.connection.settimeout(previous_timeout)
        _acknowledge_verified_upload(handler, digest, result)
    else:
        raise WorkloadError('unsupported object operation', 405)
    return True


class _Counted:
    """A request body that knows how much of it was read. Closing a socket with unread bytes resets the
    connection, so the sender sees `Broken pipe` and never the refusal; a bounded chunk is read out first."""
    def __init__(self, stream):
        self.stream, self.taken = stream, 0

    def read(self, size):
        part = self.stream.read(size)
        self.taken += len(part)
        return part

    def drain(self, length):
        try:
            while self.taken < length and self.read(min(1024*1024, length-self.taken)):
                pass
        except OSError:
            pass  # the sender is gone; there is nobody left to tell


CONTENT_RANGE = re.compile(r'bytes ([0-9]{1,15})-([0-9]{1,15})/([0-9]{1,15})')


def route_resumable_upload(handler, principal, method, digest):
    """GET objects/<digest>/upload -> {offset}; PUT with Content-Range appends one chunk.

    Additive: an authority without these routes answers 404 and the client falls back
    to the single-request PUT. Ownership and fencing are exactly those of PUT."""
    blobs, store = handler.server.blobs, handler.server.store
    digest = blobs.digest(digest)
    owner = attempt_owner(store, principal, handler.headers) if principal.role == 'worker' else principal.id
    if method == 'GET':
        done = blobs.completed_size(owner, digest)
        handler.respond(200, {'digest': digest, 'offset': blobs.upload_offset(owner, digest) if done is None else done,
                              'size': done, 'complete': done is not None})
        return True
    if method != 'PUT':
        raise WorkloadError('unsupported object operation', 405)
    if handler.headers.get('Transfer-Encoding'):
        raise WorkloadError('transfer encoding is not supported')
    match = CONTENT_RANGE.fullmatch(handler.headers.get('Content-Range', ''))
    try:
        length = int(handler.headers.get('Content-Length', '-1'))
    except ValueError:
        length = -1
    if not match:
        raise WorkloadError('Content-Range required', 400)
    first, last, total = map(int, match.groups())
    if length != last-first+1:
        raise WorkloadError('content length must equal the range', 400)
    previous, body = handler.connection.gettimeout(), None
    handler.connection.settimeout(OBJECT_UPLOAD_IDLE_TIMEOUT_SECONDS)
    try:
        chunk_digest = handler.headers.get('X-Chunk-Digest')
        if chunk_digest is not None and not re.fullmatch('[0-9a-f]{64}', chunk_digest):
            raise WorkloadError('invalid chunk digest', 400)
        body = _Counted(handler.rfile)
        result = blobs.put_range(owner, digest, total, first, length, body, chunk_digest)
    except WorkloadError as error:
        if body is not None:
            logging.warning('upload %s chunk at %d of %d refused (%s): %s', digest[:12], first, total, error.status, error)
            if length <= blobs.MAX_CHUNK_BYTES:
                body.drain(length)
        if hasattr(error, 'offset'):
            handler.respond(409, {'error': str(error), 'offset': error.offset})
            return True
        raise
    finally:
        handler.connection.settimeout(previous)
    handler._body_consumed = True
    if result['complete']:
        _acknowledge_verified_upload(handler, digest, result)
    else:
        handler.respond(200, result)
    return True
