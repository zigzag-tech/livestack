"""Real authority behind an HTTP fault proxy; the proxy owns no product state."""
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from livestack_node.workloads.client import WorkloadClient
from livestack_node.workloads.http import Principal, WorkloadServer
from livestack_node.workloads.model import WorkloadError
from livestack_node.workloads.store import WorkloadStore
from livestack_node.workloads.transfer import InputTransfer
from livestack_node.workloads.download import download_into


@pytest.mark.parametrize('fault', ['disconnect', 'wrong-offset', 'corrupt-bytes', 'always-disconnect'])
def test_resume_through_real_authority_and_fault_proxy(tmp_path, fault):
    store = WorkloadStore(tmp_path/'authority.sqlite', handlers={'test.v1'})
    authority = WorkloadServer(('127.0.0.1', 0), store, [Principal('owner', 'a'*32, 'caller', ('test.v1',))])
    upstream = Thread(target=authority.serve_forever, daemon=True); upstream.start()
    ranges = []

    class FaultProxy(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass

        def do_GET(self):
            ranges.append(self.headers.get('Range'))
            conn = http.client.HTTPConnection('127.0.0.1', authority.server_port, timeout=5)
            try:
                headers = dict(self.headers)
                headers.pop('X-Harmony-Block-Encoding', None)
                conn.request('GET', self.path, headers=headers)
                response = conn.getresponse()
                self.send_response(response.status)
                for key, value in response.getheaders():
                    if fault == 'wrong-offset' and key.lower() == 'content-range':
                        value = 'bytes 0-9/10'
                    self.send_header(key, value)
                self.end_headers()
                self.close_connection = True
                if len(ranges) == 1 or fault == 'always-disconnect':
                    self.wfile.write(response.read(65536))
                    return
                while chunk := response.read(65536):
                    if fault == 'corrupt-bytes':
                        chunk = bytes([chunk[0] ^ 1])+chunk[1:]
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                conn.close()

    proxy = ThreadingHTTPServer(('127.0.0.1', 0), FaultProxy)
    proxy_thread = Thread(target=proxy.serve_forever, daemon=True); proxy_thread.start()
    try:
        content = bytes(range(256))*8192
        source = tmp_path/'input'; source.write_bytes(content)
        direct = WorkloadClient(f'http://127.0.0.1:{authority.server_port}', 'a'*32)
        receipt = InputTransfer(direct).put(source)
        client = WorkloadClient(f'http://127.0.0.1:{proxy.server_port}', 'a'*32)
        destination = tmp_path/'destination'
        if fault == 'disconnect':
            InputTransfer(client).get(receipt['digest'], destination)
            assert destination.read_bytes() == content
            # The reset halved the block (4 MiB -> 2 MiB): a reset costs at most one smaller block.
            assert ranges == [None, 'bytes=65536-2162687']
        elif fault in ('wrong-offset', 'corrupt-bytes'):
            message = 'range does not match' if fault == 'wrong-offset' else 'content does not match'
            with pytest.raises(WorkloadError, match=message):
                InputTransfer(client).get(receipt['digest'], destination)
            assert not destination.exists()
            assert not list(tmp_path.glob('.download-*'))
            assert len(ranges) == 2, 'identity errors are not retried'
        else:
            with destination.open('wb') as out, pytest.raises(WorkloadError, match='retry budget') as caught:
                download_into(client, receipt['digest'], {'Authorization': 'Bearer '+client.token}, out,
                              4*1024*1024, max_failures=2)
            assert 'last error:' in str(caught.value), \
                'the budget verdict must carry the transport failure that caused it'
            assert len(ranges) == 3, 'progress does not reset the total retry bound'
    finally:
        proxy.shutdown(); proxy_thread.join(5); proxy.server_close()
        authority.shutdown(); upstream.join(5); authority.server_close()


def test_first_request_dropped_before_any_byte_keeps_negotiated_first_block(tmp_path):
    """The block-encoding header passes through, so the authority answers an unranged GET with its
    negotiated first block (206, 4 MiB). A drop before any byte halves the client's block; the retry is
    still unranged and must accept that first block, not compare it with the halved size
    (seen live 2026-12-23 on a meshlink route: 'download range does not match requested offset')."""
    store = WorkloadStore(tmp_path/'authority.sqlite', handlers={'test.v1'})
    authority = WorkloadServer(('127.0.0.1', 0), store, [Principal('owner', 'a'*32, 'caller', ('test.v1',))])
    upstream = Thread(target=authority.serve_forever, daemon=True); upstream.start()
    ranges = []

    class DropFirst(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, *args):
            pass

        def do_GET(self):
            ranges.append(self.headers.get('Range'))
            if len(ranges) == 1:
                self.close_connection = True  # Remote end closed connection without response
                return
            conn = http.client.HTTPConnection('127.0.0.1', authority.server_port, timeout=5)
            try:
                conn.request('GET', self.path, headers=dict(self.headers))
                response = conn.getresponse()
                self.send_response(response.status)
                for key, value in response.getheaders():
                    self.send_header(key, value)
                self.end_headers()
                self.close_connection = True
                while chunk := response.read(65536):
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                conn.close()

    proxy = ThreadingHTTPServer(('127.0.0.1', 0), DropFirst)
    proxy_thread = Thread(target=proxy.serve_forever, daemon=True); proxy_thread.start()
    try:
        content = bytes(range(256))*(5*4096)  # 5 MiB: more than the halved block and the first block
        source = tmp_path/'input'; source.write_bytes(content)
        receipt = InputTransfer(WorkloadClient(f'http://127.0.0.1:{authority.server_port}', 'a'*32)).put(source)
        client = WorkloadClient(f'http://127.0.0.1:{proxy.server_port}', 'a'*32)
        destination = tmp_path/'destination'
        with destination.open('wb') as out:
            download_into(client, receipt['digest'], {'Authorization': 'Bearer '+client.token}, out, 64*1024*1024)
        assert destination.read_bytes() == content
        assert ranges[:2] == [None, None], 'the retry of a first request is still unranged'
    finally:
        proxy.shutdown(); proxy_thread.join(5); proxy.server_close()
        authority.shutdown(); upstream.join(5); authority.server_close()
