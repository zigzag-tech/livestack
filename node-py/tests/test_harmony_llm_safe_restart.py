"""safe_restart.py restarts harmony-llm only when the node says nothing is in flight.

2026-12-02: restarts judged idle from the journal cut a live story run (a critic call
503'd on one node; another refused connections for 100 s). The node's own counters are
the truth; these tests drive the script against an HTTP node answering in the real
shapes, and pin those shapes against the real server so the field names cannot drift."""
import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

HL = Path(__file__).resolve().parents[1] / "examples" / "harmony-llm"
spec = importlib.util.spec_from_file_location("harmony_llm_safe_restart", HL / "safe_restart.py")
sr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sr)


class _Node:
    def __init__(self):
        self.facade_in_flight, self.queue_in_flight, self.waiting = 0, 0, 0
        self.loading, self.source, self.down = False, "server", False

    def body(self, path):
        if path == "/livestack/capability":
            return {"load": {"in_flight": self.facade_in_flight, "in_flight_source": self.source}}
        if path == "/livestack/residence":
            return {"units": [{"kind": "inkling_mini", "queue": {
                "in_flight": self.queue_in_flight, "waiting": self.waiting}}]}
        if path == "/health":
            return {"units": {"inkling_mini": {"resident": True, "loading": self.loading}}}
        return None


@pytest.fixture
def node():
    state = _Node()

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            b = None if state.down else state.body(self.path)
            if b is None:
                self.send_response(503)
                self.end_headers()
                return
            raw = json.dumps(b).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    state.base = f"http://127.0.0.1:{srv.server_address[1]}"
    yield state
    srv.shutdown()


def _run(node, tmp_path, *extra):
    marker = tmp_path / "restarted"
    rc = sr.main(["--base", node.base, "--quiet-s", "0.2", "--poll-s", "0.05",
                  "--ready-timeout-s", "5", "--restart-cmd", f"touch {marker}", *extra])
    return rc, marker.exists()


@pytest.mark.parametrize("busy", ["facade_in_flight", "queue_in_flight", "waiting", "loading"])
def test_anything_in_flight_refuses_and_never_restarts(node, tmp_path, busy):
    setattr(node, busy, True if busy == "loading" else 1)
    assert _run(node, tmp_path) == (3, False)


def test_idle_restarts(node, tmp_path):
    assert _run(node, tmp_path) == (0, True)


def test_check_only_never_restarts(node, tmp_path):
    assert _run(node, tmp_path, "--check") == (0, False)


def test_waits_for_idle_within_the_bound(node, tmp_path):
    node.facade_in_flight = 1
    threading.Timer(0.3, lambda: setattr(node, "facade_in_flight", 0)).start()
    assert _run(node, tmp_path, "--wait-s", "5") == (0, True)


def test_unreadable_or_unlabelled_counts_refuse(node, tmp_path):
    node.down = True
    assert _run(node, tmp_path) == (2, False)
    node.down, node.source = False, "leases"      # a lease-derived 0 is not "idle"
    assert _run(node, tmp_path) == (2, False)


def test_the_real_server_publishes_the_fields_the_guard_reads(tmp_path, monkeypatch):
    import os
    units = tmp_path / "units.json"
    units.write_text(json.dumps([{"name": "inkling_mini", "model": "m", "port": 8192,
                                  "footprint_gb": 22, "attributes": {"class": "llm"}}]))
    os.environ.update({"HARMONY_LLM_UNITS_FILE": str(units),
                       "HARMONY_UNIT_COSTS_FILE": str(tmp_path / "c.jsonl"),
                       "HARMONY_LLM_WARM_ON_START": "0"})
    s = importlib.util.spec_from_file_location("harmony_llm_server_sr", HL / "server.py")
    m = importlib.util.module_from_spec(s)
    sys.modules["harmony_llm_server_sr"] = m
    try:
        s.loader.exec_module(m)
    except Exception as e:
        pytest.skip(f"harmony-llm server not importable here: {e}")
    from fastapi.testclient import TestClient
    with TestClient(m.app) as c:
        load = c.get("/livestack/capability").json()["load"]
        assert load["in_flight_source"] == "server" and load["in_flight"] == 0
        q = c.get("/livestack/residence").json()["units"][0]["queue"]
        assert {"in_flight", "waiting"} <= set(q)
        assert "loading" in c.get("/health").json()["units"]["inkling_mini"]


def test_a_process_node_facade_is_read_by_its_busy_flag(node, tmp_path):
    """Process-node facades (xc-tower-ubuntu's OCR, perception, image, polytts, polyasr)
    report each unit `busy` instead of a queue; every one was refused as unreadable."""
    node.process = {"busy": False}
    orig = node.body
    node.body = lambda path: ({"units": [{"kind": "qwen_image", "busy": node.process["busy"]}]}
                              if path == "/livestack/residence" else orig(path))
    assert _run(node, tmp_path) == (0, True)
    node.process["busy"] = True
    (tmp_path / "restarted").unlink()
    assert _run(node, tmp_path) == (3, False)


def test_a_fenced_restart_drains_the_node_at_its_broker_and_closes_the_drain(node, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(sr, "_post", lambda b, p, body, t: calls.append(("POST", p, body["scope"], body["target"]))
                        or {"drain_id": "n1", "kinds": ["inkling_mini"]})
    real = sr.urllib.request.urlopen

    def urlopen(req, timeout=0):
        if getattr(req, "method", None) == "DELETE":
            calls.append(("DELETE", req.full_url))
            return type("R", (), {"read": lambda self: b"{}"})()
        return real(req, timeout=timeout)
    monkeypatch.setattr(sr.urllib.request, "urlopen", urlopen)
    fence = ["--fence", "http://broker", "--node-url", "http://n:8188/livestack"]
    assert _run(node, tmp_path, *fence) == (0, True)
    assert calls == [("POST", "/harmony/drain", "node", "http://n:8188/livestack"),
                     ("DELETE", "http://broker/harmony/drain/n1?outcome=done")]
    calls.clear()
    (tmp_path / "restarted").unlink()
    node.facade_in_flight = 1                      # busy: refused, and the fence is lifted
    assert _run(node, tmp_path, *fence) == (3, False)
    assert calls[-1] == ("DELETE", "http://broker/harmony/drain/n1?outcome=cancelled")


def test_the_broker_can_carry_out_the_whole_restart(monkeypatch):
    """openspec 2.5: safe_restart only asks the broker and reports what it says."""
    asked = []
    monkeypatch.setattr(sr, "_post", lambda b, p, body, t: asked.append(body) or
                        {"drain_id": "d1", "state": "fencing", "service": "n.service"})
    states = iter(["fencing", "acting", "verifying", "done"])
    monkeypatch.setattr(sr, "_get", lambda b, p, t: {"drain_id": "d1", "state": next(states)})
    assert sr.main(["--broker-acts", "http://b", "--node-url", "http://n:1/livestack", "--unit", "n",
                    "--poll-s", "0"]) == 0
    assert asked[0]["action"] == "restart" and asked[0]["target"] == "http://n:1/livestack"
    states = iter(["fencing", "rolled_back"])
    monkeypatch.setattr(sr, "_get", lambda b, p, t: {"drain_id": "d1", "state": next(states), "why": "x"})
    assert sr.main(["--broker-acts", "http://b", "--node-url", "http://n:1/livestack", "--poll-s", "0"]) == 2


def test_harmony_llm_reports_its_unit_rows_as_its_launch_recipe(tmp_path):
    """openspec 3.5: a host's llm-units.json can be generated from what the node reports."""
    import os
    units = tmp_path / "units.json"
    rows = [{"name": "inkling_mini", "model": "m", "port": 8192, "footprint_gb": 22,
             "attributes": {"class": "llm"}}]
    units.write_text(json.dumps(rows))
    os.environ.update({"HARMONY_LLM_UNITS_FILE": str(units),
                       "HARMONY_UNIT_COSTS_FILE": str(tmp_path / "c.jsonl"),
                       "HARMONY_LLM_WARM_ON_START": "0"})
    s = importlib.util.spec_from_file_location("harmony_llm_server_launch", HL / "server.py")
    m = importlib.util.module_from_spec(s)
    sys.modules["harmony_llm_server_launch"] = m
    try:
        s.loader.exec_module(m)
    except Exception as e:
        pytest.skip(f"harmony-llm server not importable here: {e}")
    from fastapi.testclient import TestClient
    with TestClient(m.app) as c:
        launch = c.get("/livestack/residence").json()["launch"]
    assert launch["kind"] == "harmony-llm" and launch["units"] == rows
