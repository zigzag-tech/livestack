"""The connection bound refuses a peer with only a reset; the server must say so."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
import socket
import time
from threading import Event, Thread

from livestack_node.workloads.network import BoundedRequests


def test_connection_dropped_at_bound_is_logged(caplog):
    release = Event()

    class Hold(BaseHTTPRequestHandler):
        def do_GET(self):
            release.wait(5)
            self.send_response(204)
            self.end_headers()

    class Server(BoundedRequests, ThreadingHTTPServer):
        daemon_threads = True
        max_connections = 1

        def __init__(self, *args):
            super().__init__(*args)
            self.configure_connections()

    server = Server(('127.0.0.1', 0), Hold)
    Thread(target=server.serve_forever, kwargs=dict(poll_interval=.05), daemon=True).start()
    try:
        with caplog.at_level(logging.WARNING), \
                socket.create_connection(server.server_address, timeout=5) as held:
            held.sendall(b'GET / HTTP/1.0\r\n\r\n')
            with socket.create_connection(server.server_address, timeout=5) as dropped:
                dropped.sendall(b'GET / HTTP/1.0\r\n\r\n')
                assert dropped.recv(1) == b''  # closed without an answer
            release.set()
            assert held.recv(12).startswith(b'HTTP/1.0 204')
        assert 'workload_connection_dropped_at_bound: peer=127.0.0.1 max_connections=1' in caplog.text
    finally:
        release.set()
        server.shutdown()
        server.server_close()


def test_eviction_at_bound_admits_newcomer_and_never_executes_evicted_request(tmp_path, caplog):
    # Real WorkloadServer + http.Handler + WorkloadStore on private sockets/DB.
    # connection_bound overridden to 1 so a single idle kept connection fills it.
    import http.client
    import json
    import sys
    from livestack_node.workloads.http import Principal, WorkloadServer
    from livestack_node.workloads.store import WorkloadStore

    calls = []
    class Server(WorkloadServer):
        def connection_bound(self):
            return 1

    store = WorkloadStore(tmp_path/'authority.db', handlers={'native.v1'})
    real_register = store.register
    def counted_register(*args, **kwargs):
        calls.append(1)
        return real_register(*args, **kwargs)
    store.register = counted_register

    server_errors = []
    def record_error(request, client_address):
        server_errors.append(sys.exc_info()[0])
    server = Server(('127.0.0.1', 0), store, [
        Principal('w1', 'w'*32, 'worker', worker='w1', host='h1')])
    server.handle_error = record_error
    Thread(target=server.serve_forever, kwargs=dict(poll_interval=.05), daemon=True).start()
    report = dict(boot='b1', report=dict(capacity={'cpu': 1, 'memory_bytes': 1024**2, 'disk_bytes': 1024**2},
        available={'cpu': 1, 'memory_bytes': 1024**2, 'disk_bytes': 1024**2}, labels={},
        handlers=['native.v1'], ready=True))
    body = json.dumps(report).encode()
    try:
        with caplog.at_level('INFO', logger='root'):
            victim = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
            victim.request('POST', '/v1/workloads/worker/report', body=body,
                           headers={'Authorization': 'Bearer '+'w'*32, 'Content-Type': 'application/json'})
            resp = victim.getresponse()
            assert resp.status == 200 and json.loads(resp.read())
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not server._idle:
                time.sleep(0.01)
            assert server._idle and calls == [1]

            # Incomplete second request line: still blocked in readline, socket marked _idle.
            victim.sock.sendall(b'POST /v1/workloads/worker/report HTTP/1.1')
            time.sleep(0.05)
            assert server._idle and len(calls) == 1

            incoming = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
            incoming.request('GET', '/v1/workloads/nope', headers={'Authorization': 'Bearer '+'w'*32})
            r2 = incoming.getresponse()
            r2.read()
            assert r2.status == 403  # admitted and answered by authority, not dropped
            incoming.close()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and server._open:
                time.sleep(0.01)
            assert server._open == 0 and server._evicted == set()
            victim.close()
        assert 'workload_idle_connection_evicted_at_bound' in caplog.text
        assert 'workload_connection_dropped_at_bound' not in caplog.text
        assert len(calls) == 1  # partial uncommitted request never executed store.register
        # Only kernel socket teardown (reset of the shut-down victim peer) is permitted.
        assert all(err in (ConnectionResetError, BrokenPipeError) for err in server_errors), server_errors
    finally:
        server.shutdown()
        server.server_close()
