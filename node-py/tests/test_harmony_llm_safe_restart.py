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
            self.send_response(503 if b.get("status") == "device_busy" else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            if self.path != "/harmony/drain" or not hasattr(state, "store"):
                return self.send_error(404)
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            record = state.store.start(body["scope"], body["target"], ["inkling_mini"],
                                       body["reason"], body["deadline_s"], None)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(record).encode())

        def do_DELETE(self):
            if not self.path.startswith("/harmony/drain/") or not hasattr(state, "store"):
                return self.send_error(404)
            ident, outcome = self.path.split("/")[-1].split("?outcome=")
            state.store.update(ident, state=outcome)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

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
                           marker=tmp_path / "restarted", changed=False, leases=[], out={})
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
            if path == "/harmony/device-leases":
                return {"device_leases": case.leases, "out_of_service": case.out}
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

    monkeypatch.setattr(sr, "leased_cards", lambda _: [])

    def probe(current, _broker):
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

    def late_busy(_, broker):
        return ["in flight"] if len(times) > 3 else probe(deps, broker)

    monkeypatch.setattr(sr, "_dependent_activity", late_busy)
    with pytest.raises(BlockingIOError, match="in flight"):
        sr._idle_dependencies(args, deadline=clock[0])


# A real host cannot safely be put under memory pressure or leased between
# two safety checks. Keep the HTTP paths, drain records and dispatch real.
@pytest.fixture
def reload_node(node, tmp_path):
    from livestack_node.drains import DrainStore
    node.store = DrainStore(str(tmp_path / "drains.json"))
    node.capacity_reads = 0
    node.flags = ["--fence", node.base, "--node-url", node.base + "/livestack"]
    node.resident = {"kind": "inkling_mini", "resident": True,
                     "queue": {"in_flight": 0, "waiting": 0},
                     "footprint": {"ram_bytes": 24 * GiB}, "host_held_bytes": 5 * GiB}
    node.residence = {"host_id": "one", "device_id": "one/gpu",
                      "host_mem": {"available_bytes": 43 * GiB}, "units": [node.resident]}
    node.card = {"host": "one", "device": "one/gpu", "leased": None, "residents": ["inkling_mini"]}
    node.advert = {"host": "one", "as_of": sr.time.monotonic(), "cards": [node.card],
                   "hosts": {"one": {"ram_bytes": 19 * GiB}}}
    original = node.body

    def response(path):
        if path == "/livestack/residence":
            return node.residence
        if path == "/harmony/capacity":
            node.capacity_reads += 1
            if node.store.records and hasattr(node, "during"):
                node.during()
            return node.advert
        return original(path)

    node.body = response
    return node


GiB = 1024 ** 3


def test_idle_model_cannot_restart_into_promised_ram(reload_node, tmp_path, capsys):
    node = reload_node
    node.advert["hosts"]["one"]["ram_bytes"] = 11 * GiB
    assert _run(node, tmp_path, *node.flags) == (3, False)
    assert not node.store.records
    assert "reload" in capsys.readouterr().out


def test_reload_fit_is_checked_at_both_boundaries(reload_node, tmp_path):
    node = reload_node
    assert _run(node, tmp_path, *node.flags) == (0, True)
    assert node.capacity_reads == 2
    assert [r["state"] for r in node.store.records.values()] == ["done"]


@pytest.mark.parametrize("change,code", [("pressure", 3), ("lease", 3), ("lost", 2)])
def test_reload_shortfall_after_idle_cancels_only_our_fence(reload_node, tmp_path, change, code):
    node = reload_node

    def arrival():
        if change == "pressure":
            node.advert["hosts"]["one"]["ram_bytes"] -= 1
        elif change == "lease":
            node.card["leased"] = "exclusive"
        else:
            node.advert["hosts"].clear()

    node.during = arrival
    assert _run(node, tmp_path, *node.flags) == (code, False)
    assert [r["state"] for r in node.store.records.values()] == ["cancelled"]


@pytest.mark.parametrize("field", ["negative", "stale", "future", "malformed", "ambiguous", "resident",
                                   "device", "host", "budget", "clock", "oversize", "credit"])
def test_invalid_reload_proof_stops_before_drain(reload_node, tmp_path, field):
    n, a = reload_node, reload_node.advert
    if field == "negative":
        n.resident["footprint"]["ram_bytes"] = -1
    elif field == "stale":
        a["as_of"] -= 30
    elif field == "future":
        a["as_of"] += 60
    elif field == "malformed":
        n.resident["footprint"]["ram_bytes"] = True
    elif field == "ambiguous":
        a["cards"].append(dict(n.card))
    elif field == "resident":
        n.card["residents"].clear()
    elif field == "device":
        n.card["device"] = "two/gpu"
    elif field == "host":
        a["host"] = "other"
    elif field == "budget":
        a["hosts"]["one"]["ram_bytes"] = float("inf")
    elif field == "clock":
        a["as_of"] = None
    elif field == "oversize":
        a["hosts"]["one"]["ram_bytes"] = 10 ** 400
    elif field == "credit":
        n.resident["host_held_bytes"] = "more"
    assert _run(n, tmp_path, *n.flags, "--check") == (2, False)
    assert not n.store.records


def test_reclaim_cannot_cross_model_boundaries(reload_node, tmp_path):
    n = reload_node
    n.resident["host_held_bytes"] = 44 * GiB
    n.residence["units"].append({"kind": "second", "resident": True,
                                 "queue": {"in_flight": 0, "waiting": 0}, "footprint": {"ram_bytes": 20 * GiB}})
    n.card["residents"].append("second")
    assert _run(n, tmp_path, *n.flags) == (3, False)
    assert not n.store.records


def test_no_credit_for_missing_measurement_and_no_charge_for_cold_units(reload_node, tmp_path):
    n = reload_node
    del n.resident["host_held_bytes"]
    assert _run(n, tmp_path, *n.flags, "--check") == (3, False)
    n.resident["resident"] = False
    assert _run(n, tmp_path, *n.flags, "--check") == (0, False)
    assert n.capacity_reads == 1


# No clock can advance past NaN or infinity. No command should ever run
# with an unbounded wait, even if one invocation happens to find an idle node.
@pytest.mark.parametrize("flag", ["--wait-s", "--poll-s", "--quiet-s", "--ready-timeout-s"])
def test_unbounded_guard_windows_fail_before_reading_the_service(tmp_path, flag):
    assert sr.main([flag, "nan", "--restart-cmd", f"touch {tmp_path / 'unsafe'}"]) == 2
    assert not (tmp_path / "unsafe").exists()


def test_new_reader_while_proving_reload_prevents_dispatch(reload_node, tmp_path):
    node = reload_node
    node.during = lambda: setattr(node, "facade_in_flight", 1)
    assert _run(node, tmp_path, *node.flags) == (3, False)
    assert [r["state"] for r in node.store.records.values()] == ["cancelled"]


@pytest.mark.parametrize("flaw", [None, "not part of a facade", "mesh listener", "second listener", "foreign owner"])
def test_a_sidecar_is_verified_by_its_owner_and_its_connections(monkeypatch, flaw):
    """zz-leaky 2026-12-30: CosyVoice is PartOf polytts and announces nothing, so every broker
    restart was refused while it ran."""
    facade, sidecar = "polytts.service", "harmony-cosyvoice.service"
    monkeypatch.setattr(sr, "_dependent_services", lambda: {sidecar: 102, facade: 101})
    monkeypatch.setattr(sr, "_get", lambda *_: {"peers": [{"peer": "http://100.64.0.8:8220/livestack"}]})
    monkeypatch.setattr(sr, "_service_info", lambda names: {
        n: {"ConsistsOf": "" if flaw == "not part of a facade" else sidecar} for n in names})
    table = {8220: {101}, 8101: {102, 103} if flaw == "foreign owner" else {102}}
    if flaw == "second listener":
        table[8102] = {102}

    def ports(addresses=None):
        return {} if addresses and flaw == "mesh listener" else table
    monkeypatch.setattr(sr, "_local_ports", ports)
    if flaw:
        with pytest.raises(RuntimeError, match="no unique registered local listener for " + sidecar):
            sr._dependencies("http://broker")
        return
    deps = sr._dependencies("http://broker")
    assert deps == {facade: (101, "http://127.0.0.1:8220"), sidecar: (102, "sidecar://127.0.0.1:8101")}
    monkeypatch.setattr(sr, "activity", lambda *_, **__: [])
    monkeypatch.setattr(sr, "local_clients", lambda url: url.endswith(":8101"))
    assert sr._dependent_activity(deps) == [sidecar + ": open connection"]
    monkeypatch.setattr(sr, "local_clients", lambda url: False)
    assert sr._dependent_activity(deps) == []


@pytest.mark.parametrize("awake,owners", [(False, None), (True, {102}), (True, {1, 102}), (True, {102, 103})])
def test_a_sidecar_started_by_a_socket(monkeypatch, awake, owners):
    """zz-dragon 2026-12-30: CosyVoice starts from a socket that is PartOf polytts. The guard refused
    every restart, because a socket is no service and systemd names no main process for it."""
    main, facade, socket, sidecar = (
        "livestack-hostd.service", "polytts.service", "harmony-cosyvoice.socket", "harmony-cosyvoice.service")
    facts = {main: {"MainPID": "53", "RequiredBy": f"{facade} {sidecar}"},
             facade: {"MainPID": "101", "ConsistsOf": socket},
             socket: {"BoundBy": sidecar, "Triggers": sidecar},
             sidecar: {"MainPID": "102"} if awake else {"MainPID": "0", "ActiveState": "inactive"}}

    def show(cmd, **_):
        blank = {"ActiveState": "active", "Triggers": "", **{e: "" for e in sr._STOP_EDGES}}
        return "\n\n".join("\n".join(f"{k}={v}" for k, v in {"Id": n, **blank, **facts[n]}.items())
                           for n in cmd[cmd.index("--") + 1:])
    monkeypatch.setattr(sr.subprocess, "check_output", show)
    monkeypatch.setattr(sr, "_get", lambda *_: {"peers": [{"peer": "http://100.64.0.33:8100/livestack"}]})
    monkeypatch.setattr(sr, "_local_ports", lambda *_: {8100: {101}, **({8101: owners} if awake else {})})
    speech = {facade: (101, "http://127.0.0.1:8100")}
    if awake and 103 in owners:
        with pytest.raises(RuntimeError, match="no unique registered local listener for " + sidecar):
            sr._dependencies("http://broker")
        return
    deps = sr._dependencies("http://broker")
    assert deps == {**speech, **({sidecar: (102, "sidecar://127.0.0.1:8101#on-demand")} if awake else {})}
    assert sr.must_return(deps) == {facade: "http://127.0.0.1:8100"}       # it comes back when someone calls it
    monkeypatch.setattr(sr, "activity", lambda *_, **__: [])
    monkeypatch.setattr(sr, "local_clients", lambda url: sr.urllib.parse.urlsplit(url).port == 8101)
    assert sr._dependent_activity(deps) == ([sidecar + ": open connection"] if awake else [])


@pytest.mark.parametrize("health,ok", [({"status": "ok"}, True), ({"ok": True}, True), ({}, False), ({"ok": 1}, False),
                                       ({"ok": False}, False), ({"ok": True, "status": "device_busy"}, False)])
def test_both_ways_a_worker_says_it_is_healthy(monkeypatch, health, ok):
    answers = {"/livestack/capability": {"load": {"in_flight": 0, "in_flight_source": "server"}},
               "/livestack/residence": {"units": [{"kind": "image", "busy": False}]}, "/health": health}
    monkeypatch.setattr(sr, "_get", lambda _base, path, _timeout: answers[path])
    if ok:
        assert sr.activity("http://worker", strict=True) == []
    else:
        with pytest.raises(RuntimeError, match="health is not ok"):
            sr.activity("http://worker", strict=True)


LEASE = {"device_id": "h/gpu0", "owner": "train", "state": "exclusive"}


def _facade_of_a_leased_card(node, **more):
    original = node.body
    node.body = lambda path: ({"status": "device_busy", "detail": "device held exclusively by train", **more} if path == "/health"
                              else {**original(path), "device_id": "h/gpu0"} if path == "/livestack/capability" else original(path))


def test_a_leased_card_is_known_to_be_busy_and_the_broker_can_take_over(linked, node, monkeypatch, capsys):
    """zz-whitby, 2026-12-30: the facades answered 503 while a training held the card, and the guard
    called them unreadable."""
    _facade_of_a_leased_card(node)
    linked.leases = [LEASE]
    assert linked.run() == 3
    said = capsys.readouterr().err
    assert "leased whole by train" in said and "--when-done" in said
    asked = []
    monkeypatch.setattr(sr, "_post", lambda b, p, body, t: asked.append((b, p, body)) or {"id": "restart-1", "says": "waits"})
    assert linked.run("--when-done", "new release", "--by", "me") == 4
    assert asked == [("http://broker", "/harmony/restarts", {"by": "me", "why": "new release"})]
    assert not linked.marker.exists() and linked.events == []


def test_a_job_on_a_card_no_facade_watches_is_seen_too(linked):
    linked.linked, linked.leases = False, [LEASE]
    assert linked.run() == 3 and not linked.marker.exists()
    linked.leases = []
    assert linked.run() == 0


def test_a_busy_card_nobody_vouches_for_stays_unreadable(linked, node, monkeypatch):
    monkeypatch.setattr(sr.time, "sleep", lambda s: None)
    _facade_of_a_leased_card(node, degraded=True)
    assert linked.run() == 2                                    # no lease, no fault
    linked.out = {"h/gpu0": "off the bus"}
    assert linked.run() == 2                                    # a fault, and the facade is ill itself
    linked.leases = [{**LEASE, "device_id": "h/gpu1"}]
    with monkeypatch.context() as m:
        m.setattr(sr, "leased_cards", lambda b: [])
        assert linked.run() == 2                                # the lease is on another card
    assert not linked.marker.exists() and linked.events == []


def test_a_well_facade_of_a_card_that_is_out_does_not_block(linked, node):
    _facade_of_a_leased_card(node, degraded=False)
    linked.out = {"h/gpu0": "off the bus"}
    assert linked.run() == 0


def test_a_service_restarts_while_another_job_has_its_card(node, tmp_path, monkeypatch, capsys):
    _facade_of_a_leased_card(node)
    read = sr._get
    monkeypatch.setattr(sr, "_get", lambda b, p, t: {"device_leases": [LEASE]} if p == "/harmony/device-leases" else read(b, p, t))
    assert _run(node, tmp_path) == (0, True)
    assert "leased whole by train; the service itself is idle" in capsys.readouterr().out
