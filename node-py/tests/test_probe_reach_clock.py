"""A peer probe waits as long as THAT peer's path takes to answer (meshlink
ReachClock), not a fixed 5 s. 2026-12-13: a relayed cross-Pacific path
answering in 0.5-3.1 s missed a fixed 5 s often enough that a healthy speech
node was marked suspect for every caller.

Runs against the real binding: LIVESTACK_MESHLINK_DIR at a meshlink checkout
with a built mesh_route_py, or the wheel in the venv."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from livestack_node import meshlink_runtime
from livestack_node.hostbroker import RestPeer

meshlink_runtime.probe()
pytestmark = pytest.mark.skipif(meshlink_runtime.reach_clock(log=lambda _m: None) is None,
                                reason="mesh_route_py with ReachClock is not installed")


@pytest.fixture
def node():
    state = {"delay": 0.0}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            time.sleep(state["delay"])
            body = json.dumps({"units": [], "device_id": "d", "host_id": "h"}).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass  # the prober gave up first

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield state, f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_a_slow_path_is_given_the_time_it_takes(node):
    state, base = node
    peer = RestPeer(base)
    state["delay"] = 1.2
    for _ in range(3):
        peer.refresh()                       # each answer teaches the clock this path
    assert peer._reach.deadline_ms() >= 2400  # at least twice the path's round trip


def test_a_silence_backs_off_and_the_next_probe_answers(node):
    state, base = node
    peer = RestPeer(base)
    for _ in range(5):
        peer.refresh()                       # a fast path: the floor, 1 s
    assert peer._reach.deadline_ms() == 1000
    state["delay"] = 1.5                     # the path slows past the deadline
    with pytest.raises(Exception) as e:
        peer.refresh()
    assert "timed out" in str(e.value).lower()
    assert peer._reach.silences() == 1 and peer._reach.deadline_ms() == 2000
    peer.refresh()                           # given 2 s, the 1.5 s answer lands
    assert peer._reach.silences() == 0


def test_a_refusal_is_not_counted_as_a_slow_path():
    peer = RestPeer("http://127.0.0.1:9")    # discard port: nothing listens
    with pytest.raises(Exception):
        peer.refresh()
    assert peer._reach.silences() == 0
