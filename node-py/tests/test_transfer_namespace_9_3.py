"""Namespace isolation and runtime expiry refusals for workload upload grants (umbrella task 9.3)."""
import hashlib
import http.client
import json

from livestack_node.workloads.http import Principal, WorkloadServer
from livestack_node.workloads.store import WorkloadStore
from threading import Thread

DATA = b'namespace comparison fixture payload'
DIGEST = hashlib.sha256(DATA).hexdigest()
OTHER_DIGEST = hashlib.sha256(b'other payload').hexdigest()
OWNER = 'a' * 32
OTHER = 'b' * 32


def make(tmp_path, now=None):
    store = WorkloadStore(tmp_path / 'jobs.db', handlers={'test.v1'}, clock=(lambda: now[0]) if now else None) \
        if now else WorkloadStore(tmp_path / 'jobs.db', handlers={'test.v1'})
    server = WorkloadServer(('127.0.0.1', 0), store, [
        Principal(OWNER, OWNER, 'caller', ('test.v1',), upload_grants=True),
        Principal(OTHER, OTHER, 'caller', ('test.v1',), upload_grants=True),
    ])
    Thread(target=server.serve_forever, daemon=True).start()
    return server


def call(server, method, path, token, body=None, data=None):
    conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
    h = {'Authorization': f'Bearer {token}'}
    payload = data
    if body is not None:
        payload = json.dumps(body).encode()
        h['Content-Type'] = 'application/json'
    conn.request(method, path if path.startswith('/') else '/v1/workloads/' + path, body=payload, headers=h)
    r = conn.getresponse()
    raw = r.read()
    conn.close()
    try:
        out = json.loads(raw or b'{}')
    except ValueError:
        out = {'raw_len': len(raw)}
    return r.status, out


def test_expired_grant_put_refuses_410_and_stores_no_object(tmp_path):
    now = [1000.0]
    server = make(tmp_path, now=now)
    try:
        status, grant = call(server, 'POST', 'upload-grants', OWNER,
                             dict(request_id='exp-1', digest=DIGEST, size=len(DATA), expires_in_seconds=60))
        assert status == 200
        assert grant['upload_url'].endswith(f"/v1/workloads/upload-grants/{grant['grant_id']}/objects/{DIGEST}")
        now[0] = 1061.0
        code, body = call(server, 'PUT', f"upload-grants/{grant['grant_id']}/objects/{DIGEST}", grant['capability'], data=DATA)
        assert code == 410, body
        assert body.get('error') == 'upload_grant_expired' or 'expired' in json.dumps(body)
        # Grant state is expired and retry PUT also refuses (no partial or late write into CAS).
        st = call(server, 'GET', 'upload-grants/exp-1', OWNER)[1]
        assert st['state'] == 'expired'
        code2, _ = call(server, 'PUT', f"upload-grants/{grant['grant_id']}/objects/{DIGEST}", grant['capability'], data=DATA)
        assert code2 == 410
    finally:
        server.shutdown()


def test_owner_namespace_injection_and_wrong_object_capability_refused(tmp_path):
    server = make(tmp_path)
    try:
        # Explicit owner field cannot target another principal's object namespace even for authorized caller.
        code, body = call(server, 'POST', 'upload-grants', OWNER,
                          dict(owner=OTHER, request_id='evil-owner', digest=DIGEST, size=len(DATA)))
        assert code == 403, (code, body)
        # Neither owner has a grant recorded under request id evil-owner.
        assert call(server, 'GET', 'upload-grants/evil-owner', OWNER)[0] == 404
        assert call(server, 'GET', 'upload-grants/evil-owner', OTHER)[0] == 404

        _, grant = call(server, 'POST', 'upload-grants', OWNER,
                        dict(request_id='bound-digest', digest=DIGEST, size=len(DATA)))
        # Capability bound to DIGEST cannot upload to OTHER_DIGEST path.
        code2, _ = call(server, 'PUT', f"upload-grants/{grant['grant_id']}/objects/{OTHER_DIGEST}", grant['capability'], data=DATA)
        assert code2 == 403
        assert call(server, 'GET', 'upload-grants/bound-digest', OWNER)[1]['state'] == 'issued'
    finally:
        server.shutdown()


def test_capability_cannot_write_benchday_style_key_paths(tmp_path):
    server = make(tmp_path)
    try:
        _, grant = call(server, 'POST', 'upload-grants', OWNER,
                        dict(request_id='ns-sep', digest=DIGEST, size=len(DATA)))
        for path in [
            f"/uploads/{OWNER}/phone-log/obj",
            f"/v1/blobs/claims",
            f"/v1/workloads/objects/{OTHER_DIGEST}/upload",
        ]:
            code, _ = call(server, 'PUT', path, grant['capability'], data=DATA)
            assert not (200 <= code < 300), (path, code)
        assert call(server, 'GET', 'upload-grants/ns-sep', OWNER)[1]['state'] == 'issued'
    finally:
        server.shutdown()
