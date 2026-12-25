"""host_release.device_fences: the rollout's read of a host's exclusive device fences, against a real HTTP server
standing in for the host broker's `GET /harmony/device-leases` (hostd.py). Unknown is never "no fence"."""
import json
import socket
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import pytest

from livestack_node.workloads import host_release, rollout

LEASE = dict(request_id='r', lease_id='l', device_id='zz-tower0/047c916a', owner='histo-reader', state='exclusive',
             min_free_bytes=22 * 2**30, expires_at=1.0, blockers=[])


@pytest.fixture
def broker():
    answer = dict(body=b'{"device_leases": []}')

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(answer['body'])

        def log_message(self, *args):
            pass

    server = HTTPServer(('127.0.0.1', 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    yield answer, f'http://127.0.0.1:{server.server_port}/harmony/device-leases'
    server.shutdown(); server.server_close()


def refused_url():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return f'http://127.0.0.1:{s.getsockname()[1]}/harmony/device-leases'


def test_an_active_lease_is_a_fence_and_a_released_one_is_not(broker):
    answer, url = broker
    answer['body'] = json.dumps(dict(device_leases=[LEASE, dict(LEASE, device_id='x', state='released')])).encode()
    fence = host_release.device_fences(url)
    assert fence == dict(state='fenced', leases=[dict(device_id='zz-tower0/047c916a', owner='histo-reader',
                                                      state='exclusive')])
    assert host_release.fence_failure(fence)[0] == 'host_fenced'
    assert rollout.fence_refusal(fence) == 'host_fenced:zz-tower0/047c916a:histo-reader'
    for state in ('draining', 'expired_draining'):
        answer['body'] = json.dumps(dict(device_leases=[dict(LEASE, state=state)])).encode()
        assert host_release.device_fences(url)['state'] == 'fenced'
    answer['body'] = b'{"device_leases": []}'
    assert host_release.device_fences(url) == dict(state='clear', leases=[])
    assert host_release.fence_failure(dict(state='clear', leases=[])) is None


def test_unknown_is_never_no_fence(broker, tmp_path):
    answer, url = broker
    answer['body'] = b'not json'
    fence = host_release.device_fences(url)
    assert fence['state'] == 'unknown' and fence['reason'].startswith('broker_answer_unreadable')
    assert host_release.fence_failure(fence)[0] == 'host_fence_unknown'
    assert rollout.fence_refusal(fence).startswith('host_fence_unknown:broker_answer_unreadable')
    unit = tmp_path / 'livestack-hostd.service'
    unit.write_text('[Service]\n')
    stopped = host_release.device_fences(refused_url(), unit_files=(str(unit),))
    assert stopped == dict(state='unknown', leases=[], reason='broker_refused_connection'), 'hostd installed but down'
    assert host_release.device_fences(refused_url(), unit_files=(str(tmp_path / 'absent'),)) == \
        dict(state='no_broker', leases=[])
    assert rollout.fence_refusal(dict(state='no_broker', leases=[])) is None
    assert rollout.fence_refusal(None) == 'host_fence_unknown'
