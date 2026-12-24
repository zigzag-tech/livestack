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


@pytest.mark.parametrize("sample", [None, True, -1, "0"])
def test_invalid_open_counter_cannot_authorize_a_restart(node, tmp_path, sample):
    original = node.body

    def body(path):
        data = original(path)
        if path == "/livestack/capability":
            data["load"]["requests_open"] = sample
        if path == "/health":
            data["requests_open"] = 0
        return data

    node.body = body
    assert _run(node, tmp_path) == (2, False)


def test_legacy_llm_guard_checks_the_listener_before_dispatch(node, tmp_path):
    import socket
    import urllib.parse

    if not sys.platform.startswith("linux"):
        pytest.skip("Linux listener handover")
    original = node.body

    def body(path):
        data = original(path)
        if path == "/health":
            data.update(contract=1, revision="legacy")
        return data

    node.body = body
    url = urllib.parse.urlsplit(node.base)
    with socket.create_connection((url.hostname, url.port), timeout=3) as client:
        client.sendall(b"POST /v1/classifier HTTP/1.1\r\n")
        assert _run(node, tmp_path) == (3, False)
        # Finish the partial request and allow the server thread to close
        # its half of the socket. The guard still requires a quiet listener.
        client.sendall(b"Host: localhost\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
        assert client.recv(128).startswith(b"HTTP/")
    assert _run(node, tmp_path, "--wait-s", "5") == (0, True)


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
                        or {**body, "drain_id": "n1", "kinds": ["inkling_mini"]})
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
                        {**body, "drain_id": "d1", "state": "fencing", "service": "n.service"})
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


# Real HTTP activity and a real restart command. Only the host service graph
# and the drain receipt are controlled, so these tests cannot stop a service.
@pytest.fixture
def linked(node, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from urllib.parse import urlsplit

    case = SimpleNamespace(events=[], pid=101, linked=True, down_after=False,
                           port=urlsplit(node.base).port, busy_after_drain=False, fail=False,
                           marker=tmp_path / "restarted", changed=False)
    read = sr._get
    original = node.body
    node.body = lambda path: {"status": "ok", **original(path)} if path == "/health" else original(path)

    def get(base, path, timeout):
        if base == "http://broker":
            if path == "/peers":
                return {"peers": [{"peer": node.base + "/livestack"}]}
            if path == "/harmony/drain/owned-drain":
                return {"state": "drained", "drain_id": "owned-drain"}
            if path == "/harmony/admissions":
                return {"in_progress": 0, "drains": []}
            raise AssertionError(path)
        if case.down_after and case.marker.exists():
            raise TimeoutError("dependency is unavailable")
        return read(base, path, timeout)

    def drain(*args):
        case.events.append("drain")
        if case.busy_after_drain:
            node.queue_in_flight = 1
        if case.changed:
            case.pid += 1
        return True, "owned-drain"

    def graph():
        return {"speech.service": case.pid} if case.linked else {}

    monkeypatch.setattr(sr, "_get", get)
    monkeypatch.setattr(sr, "_dependent_services", graph, raising=False)
    monkeypatch.setattr(sr, "_local_ports", lambda: {case.port: {case.pid}}, raising=False)
    monkeypatch.setattr(sr, "drain_broker", drain)
    real = sr.urllib.request.urlopen

    def urlopen(req, timeout=0):
        if getattr(req, "method", None) == "DELETE":
            case.events.append(req.full_url)
            return type("R", (), {"read": lambda self: b"{}"})()
        return real(req, timeout=timeout)

    monkeypatch.setattr(sr.urllib.request, "urlopen", urlopen)
    case.run = lambda *more: sr.main(["--broker", "http://broker", "--wait-s", "0",
                                     "--poll-s", "0.01", "--quiet-s", "0.02", "--ready-timeout-s", "0.06",
                                     "--restart-cmd", "false" if case.fail else f"touch {case.marker}", *more])
    return case


def test_dependent_request_between_admissions_prevents_broker_fence(linked, node):
    node.facade_in_flight = 1
    assert linked.run() == 3
    assert not linked.marker.exists() and linked.events == []


@pytest.mark.parametrize("what", ["activity", "identity", "failed_command"])
def test_refused_broker_handover_closes_only_its_own_drain(linked, what):
    linked.busy_after_drain = what == "activity"
    linked.changed = what == "identity"
    linked.fail = what == "failed_command"
    assert linked.run() == (3 if what == "activity" else 2)
    assert not linked.marker.exists()
    assert linked.events == ["drain", "http://broker/harmony/drain/owned-drain?outcome=cancelled"]


def test_dependent_ownership_and_post_restart_health_are_verified(linked, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(sr, "_local_ports", lambda: {linked.port: {linked.pid, 102}})
        assert linked.run() == 2
        assert not linked.marker.exists() and not linked.events
    linked.down_after = True
    assert linked.run() == 2 and linked.marker.exists()


def test_wait_for_linked_server_before_opening_drain(linked, node):
    node.facade_in_flight = 1
    threading.Timer(.09, lambda: setattr(node, "facade_in_flight", 0)).start()
    assert linked.run("--wait-s", "2") == 0
    assert linked.marker.exists() and node.facade_in_flight == 0 and linked.events == ["drain"]


def test_dependency_graph_deduplicates_edges_and_fails_closed_on_unknown(monkeypatch):
    main = "livestack-hostd.service"
    speech = "speech.service"
    facts = {
        main: {"Id": main, "ActiveState": "active", "MainPID": "53", "BoundBy": speech, "RequiredBy": speech},
        speech: {"Id": speech, "ActiveState": "active", "MainPID": "102", "ConsistsOf": main},
    }
    monkeypatch.setattr(sr, "_service_info", lambda ids: {name: facts[name] for name in ids})
    assert sr._dependent_services() == {speech: 102}
    facts[speech]["MainPID"] = "0"
    with pytest.raises(RuntimeError, match="speech.service"):
        sr._dependent_services()
    facts[main]["BoundBy"] = " ".join(f"large-{i}.service" for i in range(92))
    with pytest.raises(RuntimeError, match="bound"):
        sr._dependent_services()


@pytest.mark.parametrize("flag", ["--fence", "--broker-acts"])
def test_existing_node_drain_is_not_our_restart(node, tmp_path, monkeypatch, flag):
    """hostd returns its existing scope match, including the original reason."""
    from livestack_node.drains import DrainStore

    store = DrainStore(str(tmp_path / "drains.json"))
    prior = store.start("node", node.base, ["inkling_mini"], "maintenance", 60, None)
    posted, deletes, reads = [], [], []
    original = sr.urllib.request.urlopen

    def open_at_broker(_url, path, body, _timeout):
        assert path == "/harmony/drain"
        posted.append(body)
        return store.open_matching(body["scope"], body["target"])

    def observe(request, timeout=0):
        if getattr(request, "method", None) == "DELETE":
            deletes.append(request.full_url)
            return type("R", (), {"read": lambda self: b"{}"})()
        return original(request, timeout=timeout)

    monkeypatch.setattr(sr, "_post", open_at_broker)
    monkeypatch.setattr(sr.urllib.request, "urlopen", observe)
    if flag == "--broker-acts":
        monkeypatch.setattr(sr, "_get", lambda *args: reads.append(args) or {**prior, "state": "done"})
    outcome = _run(node, tmp_path, flag, "http://broker", "--node-url", node.base)
    assert len(posted) == 1
    assert (outcome, deletes, reads) == ((2, False), [], [])
    assert store.open_matching("node", node.base) == prior


def test_drain_timeout_recovers_only_our_exact_node_and_reason(monkeypatch):
    # Only a lost response can exercise the second path without cancelling a
    # real drain. The first two records must not be mistaken for our request.
    opened = {}

    def lose_response(base, path, body, timeout):
        opened.update(body)
        raise TimeoutError()

    def recover(base, path, timeout):
        if path == "/harmony/admissions":
            return {"drains": ["other", "looks-like-us", "ours"]}
        rec = {**opened, "drain_id": path.rsplit("/", 1)[1]}
        if rec["drain_id"] == "other":
            rec["target"] = "http://another/livestack"
        if rec["drain_id"] == "looks-like-us":
            rec["reason"] += " (previous)"
        return rec

    monkeypatch.setattr(sr, "_post", lose_response)
    monkeypatch.setattr(sr, "_get", recover)
    result = sr.open_drain("http://broker", {"scope": "node", "target": "http://n/livestack"})
    assert result["drain_id"] == "ours"


def test_no_takeover_or_deletion_of_another_callers_fence(monkeypatch):
    monkeypatch.setattr(sr, "_dependent_services", lambda: {})
    monkeypatch.setattr(sr, "_post", lambda *args: {
        "reason": "safe-restart [different]", "drain_id": "theirs", "state": "drained"})
    monkeypatch.setattr(sr, "_cancel_broker_drain", lambda *args: pytest.fail("cancelled another drain"))
    monkeypatch.setattr(sr.subprocess, "run", lambda cmd: pytest.fail("attempted a restart"))
    assert sr.main(["--broker", "http://broker"]) == 2


@pytest.mark.parametrize("path", ["/health", "/livestack/residence", "/livestack/capability"])
def test_linked_service_with_partial_evidence_cannot_pass(linked, node, path):
    original = node.body
    node.body = lambda key: {"load": {"in_flight_source": "server"}} if key == path else original(key)
    assert linked.run() == 2
    assert not linked.marker.exists() and not linked.events


def test_socket_match_requires_unique_local_process(monkeypatch):
    monkeypatch.setattr(sr.subprocess, "check_output", lambda *a, **kw:
        'LISTEN 0 2048 0.0.0.0:8100 0.0.0.0:* users:(("python",pid=52,fd=4))\n'
        'LISTEN 0 2048 127.0.0.1:8120 0.0.0.0:* users:(("srv",pid=53,fd=5),("srv",pid=54,fd=5))\n'
        'LISTEN 0 2048 100.64.0.24:8101 0.0.0.0:* users:(("other",pid=55,fd=4))\n'
        'LISTEN 0 2048 0.0.0.0:8190 0.0.0.0:*\n')
    assert sr._local_ports() == {8100: {52}, 8120: {53, 54}, 8190: {None}}


# The first real HTTP probe can take longer than the entire requested quiet
# interval. A controlled clock makes this boundary deterministic under load.
def test_initial_probe_cannot_consume_the_quiet_interval(monkeypatch):
    from types import SimpleNamespace
    deps = {"speech.service": (101, "http://speech")}
    times = []
    clock = [0.0]

    def advance(seconds):
        clock[0] += seconds

    def probe(current):
        assert current == deps
        if not times:
            advance(1.0)
        times.append(clock[0])
        return []

    monkeypatch.setattr(sr, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=advance))
    monkeypatch.setattr(sr, "_dependencies", lambda _: deps)
    monkeypatch.setattr(sr, "_dependent_activity", probe)
    args = SimpleNamespace(broker="http://broker", quiet_s=0.25, poll_s=0.125)
    assert sr._idle_dependencies(args, deadline=0) == deps
    assert times == [1.0, 1.125, 1.25]

    def late_busy(_):
        return ["in flight"] if len(times) > 3 else probe(deps)

    monkeypatch.setattr(sr, "_dependent_activity", late_busy)
    with pytest.raises(BlockingIOError, match="in flight"):
        sr._idle_dependencies(args, deadline=clock[0])
