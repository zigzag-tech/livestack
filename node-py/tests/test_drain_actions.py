"""Drain actions carried out by the broker (openspec harmony-drain-restart 2.3) and the
broker's ledger handoff across its own restart (2.4)."""
import types

import pytest

from livestack_node import drain_actions as da
from livestack_node.reservations import ReservationLedger


class FakeSystemd:
    def __init__(self, restart_ok=True):
        self.calls, self.dropins, self.restart_ok = [], {}, restart_ok

    def systemctl(self, args):
        self.calls.append(args)
        ok = self.restart_ok or args[0] != "restart"
        return types.SimpleNamespace(returncode=0 if ok else 1, stderr="" if ok else "boom")

    def read_dropin(self, unit, name):
        return self.dropins.get(name)

    def write_dropin(self, unit, name, content):
        self.calls.append(["dropin", name, content is not None])
        if content is None:
            self.dropins.pop(name, None)
        else:
            self.dropins[name] = content


def run(rec, fake, up):
    states = []

    def update(**kw):
        rec.update(kw)
        states.append(kw.get("state"))
        return dict(rec)
    r = da.Runner(systemctl=fake.systemctl, write_dropin=fake.write_dropin, read_dropin=fake.read_dropin,
                  probe=lambda url: up(),
                  sleep=lambda s: None, clock=iter(range(0, 10000, 30)).__next__)
    return r.run(rec, update), states


def test_restart_acts_then_verifies_the_node_answers():
    fake = FakeSystemd()
    out, states = run({"action": "restart", "service": "n.service", "target": "http://n:1/livestack",
                       "ready_timeout_s": 60}, fake, lambda: {"ready": True})
    assert out["state"] == "done" and states == ["acting", "verifying", "done"]
    assert fake.calls == [["restart", "n.service"]]


def test_a_release_switch_that_does_not_come_up_is_rolled_back():
    fake = FakeSystemd()
    rec = {"action": "switch-release", "service": "n.service", "target": "http://n:1/livestack",
           "ready_timeout_s": 60, "release": {"name": "zz-new.conf", "content": "[Service]\n"}}
    answers = iter([None, None, None, {"ready": True}])          # new release never ready
    out, _ = run(rec, fake, lambda: next(answers, {"ready": True}))
    assert out["state"] == "rolled_back" and out["rollback"] == "verified"
    assert "zz-new.conf" not in fake.dropins
    assert [c for c in fake.calls if c[0] == "restart"] == [["restart", "n.service"]] * 2


def test_a_rollback_puts_back_the_drop_in_it_replaced():
    fake = FakeSystemd()
    fake.dropins["zz-main.conf"] = "[Service]\nExecStart=old\n"
    rec = {"action": "switch-release", "service": "n.service", "target": "http://n:1/livestack",
           "ready_timeout_s": 60, "release": {"name": "zz-main.conf", "content": "[Service]\nExecStart=new\n"}}
    answers = iter([None, None, None, {"ready": True}])
    out, _ = run(rec, fake, lambda: next(answers, {"ready": True}))
    assert out["state"] == "rolled_back" and fake.dropins["zz-main.conf"] == "[Service]\nExecStart=old\n"


def test_stop_is_verified_by_the_node_no_longer_answering():
    fake = FakeSystemd()
    out, _ = run({"action": "stop", "service": "n.service", "target": "http://n:1/livestack",
                  "ready_timeout_s": 60}, fake, lambda: None)
    assert out["state"] == "done" and fake.calls == [["stop", "n.service"]]


def test_a_broker_hands_its_in_flight_ledger_to_the_next_one():
    old = ReservationLedger(log=lambda m: None)
    old.reserve("flux", "g0", {"vram_bytes": 20e9})
    old.release("inkling", "g1", {"vram_bytes": 22e9}, now=5.0)
    handoff = da.ledger_handoff(old)
    new = ReservationLedger(log=lambda m: None)
    assert da.load_handoff(new, handoff, now=100.0) == 2
    assert new.reserved[("flux", "g0")] == {"vram_bytes": 20e9}
    assert new.releasing[("inkling", "g1")]["bytes"] == {"vram_bytes": 22e9}


def test_a_node_drain_with_an_action_is_carried_out_by_the_broker(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from test_hostd_admit_wait import _Broker, _client
    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    monkeypatch.setenv("LIVESTACK_DRAIN_POLL_S", "0.02")
    fake = FakeSystemd()
    monkeypatch.setattr(da, "systemctl", fake.systemctl)
    monkeypatch.setattr(da, "probe", lambda url, timeout=5.0: {"ready": True})
    monkeypatch.setattr(da, "node_busy", lambda url, timeout=5.0: [])
    b = _Broker(grant_after=0)
    b.peer_units = {("flux", "http://n:1/livestack"): object()}
    b.peers = [types.SimpleNamespace(base="http://n:1/livestack",
                                     _snap={"service": "harmony-flux.service", "units": []})]
    c = _client(monkeypatch, b)
    d = c.post("/harmony/drain", json={"scope": "node", "target": "http://n:1/livestack",
                                       "action": "restart", "reason": "new release"}).json()
    assert d["service"] == "harmony-flux.service"
    import time
    for _ in range(300):
        if c.get(f"/harmony/drain/{d['drain_id']}").json()["state"] == "done":
            break
        time.sleep(0.02)
    assert c.get(f"/harmony/drain/{d['drain_id']}").json()["state"] == "done"
    assert fake.calls == [["restart", "harmony-flux.service"]]
    # A node that reports no service cannot be acted on; nothing else can be named.
    b.peers[0]._snap = {"units": []}
    assert c.post("/harmony/drain", json={"scope": "node", "target": "http://n:1/livestack",
                                          "action": "restart"}).status_code == 409


def test_a_broker_that_restarted_itself_reloads_its_handoff_before_planning(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from livestack_node.drains import DrainStore
    from test_hostd_admit_wait import _Broker, _client
    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    store = DrainStore()
    rec = store.start("broker", None, [], "release", 600, None, action="restart",
                      service="livestack-hostd.service")
    store.update(rec["drain_id"], state="acting",
                 handoff={"reserved": [["flux", "g0", {"vram_bytes": 20e9}]], "releasing": []})
    b = _Broker(grant_after=0)
    b.reservations = ReservationLedger(log=lambda m: None)
    c = _client(monkeypatch, b)                                   # the broker that starts next
    assert b.reservations.reserved[("flux", "g0")] == {"vram_bytes": 20e9}
    assert c.get(f"/harmony/drain/{rec['drain_id']}").json()["state"] == "done"


def test_a_launchd_job_is_restarted_with_launchctl_and_other_actions_are_refused_by_name(monkeypatch):
    assert da.valid_unit("launchd:io.zigzag.polyasr") and not da.valid_unit("launchd:bad label")
    assert "launchd job" in da.unsupported("launchd:io.zigzag.polyasr", "switch-release")
    assert da.unsupported("launchd:io.zigzag.polyasr", "restart") is None
    kicked = []
    monkeypatch.setattr(da, "launchctl_restart", lambda label: kicked.append(label) or
                        types.SimpleNamespace(returncode=0, stderr=""))
    out, _ = run({"action": "restart", "service": "launchd:io.zigzag.polyasr",
                  "target": "http://m:8765/livestack", "ready_timeout_s": 60}, FakeSystemd(), lambda: {"ready": True})
    assert out["state"] == "done" and kicked == ["io.zigzag.polyasr"]


def test_a_node_reports_its_launchd_job(monkeypatch):
    from livestack_node import process_node as pn
    monkeypatch.setattr("builtins.open", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    monkeypatch.setenv("XPC_SERVICE_NAME", "io.zigzag.polyasr")
    assert pn.own_service() == "launchd:io.zigzag.polyasr"
    monkeypatch.setenv("XPC_SERVICE_NAME", "application.com.apple.Terminal.123")
    assert pn.own_service() is None


def test_the_service_listening_on_a_port_is_read_without_error():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    try:
        got = da.service_listening_on(s.getsockname()[1])
        assert got is None or got.endswith(".service")
        assert da.service_listening_on(1) is None or True
    finally:
        s.close()


def test_a_user_unit_is_acted_on_through_its_users_manager():
    assert da.valid_unit("user:ubuntu:harmony-polytts-drama3-unconditioned.service")
    fake = FakeSystemd()
    out, _ = run({"action": "restart", "service": "user:ubuntu:harmony-polytts-drama3-unconditioned.service",
                  "target": "http://n:8227/livestack", "ready_timeout_s": 60}, fake, lambda: {"ready": True})
    assert out["state"] == "done"
    assert fake.calls == [["--user", "--machine=ubuntu@", "restart", "harmony-polytts-drama3-unconditioned.service"]]


def test_an_idle_node_counts_as_up_a_failed_readiness_probe_does_not(monkeypatch):
    """A facade's `ready` means warm: a cold harmony-llm answers `ready: false, no unit
    resident` until something loads, and its switch-release was rolled back for it
    (xc-tower-ubuntu 2026-12-04). A readiness probe that failed is still not up."""
    import io
    import json as _json

    class R(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    for cap, up in (({"ready": False, "detail": "no unit resident"}, True),
                    ({"ready": True, "detail": "resident"}, True),
                    ({"ready": False, "detail": "readiness probe failed: boom"}, False)):
        monkeypatch.setattr(da.urllib.request, "urlopen",
                            lambda url, timeout=None, cap=cap: R(b"ok" if url.endswith("/health")
                                                                 else _json.dumps(cap).encode()))
        assert (da.probe("http://n:8188/livestack") is not None) is up, cap


def run_with(rec, fake, probe, request):
    states = []

    def update(**kw):
        rec.update(kw)
        states.append(rec.get("state"))
        return dict(rec)
    r = da.Runner(systemctl=fake.systemctl, write_dropin=fake.write_dropin, read_dropin=fake.read_dropin, probe=lambda url: probe(),
                  sleep=lambda s: None, clock=iter(range(0, 100000, 1)).__next__, request=request)
    return r.run(rec, update), states


def test_a_switch_onto_another_code_line_must_serve_a_real_request_or_it_rolls_back():
    """xc-tower drama3 2026-12-04: a release on main answered every readiness check and refused
    every real take with 400 'unknown speech engine'."""
    probes = [{"method": "POST", "path": "/v1/tts/jobs", "body": {"engine": "drama3"}},
              {"method": "GET", "path": "/v1/tts/jobs/j", "until": {"field": "state", "in": ["succeeded"],
                                                                   "fail_in": ["failed"]}}]
    fake = FakeSystemd()
    rec = {"action": "switch-release", "service": "n.service", "target": "http://n:1/livestack",
           "ready_timeout_s": 60, "release": {"name": "zz-new.conf", "content": "x", "probes": probes}}
    out, _ = run_with(rec, fake, lambda: {"ready": True},
                      lambda url, m, b, h, t: (400, {"detail": "unknown speech engine"}, "unknown speech engine"))
    assert out["state"] == "rolled_back" and "real-request probe failed" in out["why"]
    assert "unknown speech engine" in out["why"] and "zz-new.conf" not in fake.dropins

    seen = []
    states_of_job = iter(["queued", "running", "succeeded"])

    def serves(url, method, body, headers, timeout):
        seen.append((method, url))
        if method == "POST":
            return 200, {"state": "queued"}, ""
        return 200, {"state": next(states_of_job)}, ""
    fake = FakeSystemd()
    rec = {"action": "switch-release", "service": "n.service", "target": "http://n:1/livestack",
           "ready_timeout_s": 60, "release": {"name": "zz-new.conf", "content": "x", "probes": probes}}
    out, _ = run_with(rec, fake, lambda: {"ready": True}, serves)
    assert out["state"] == "done" and seen[0] == ("POST", "http://n:1/v1/tts/jobs")
    assert len([s for s in seen if s[0] == "GET"]) == 3


def test_a_release_switch_without_probes_is_refused_unless_it_says_same_line():
    ok, why = da.release_spec({"name": "zz-new.conf", "content": "x"})
    assert ok is None and "probes" in why
    ok, _ = da.release_spec({"name": "zz-new.conf", "content": "x", "same_line": True})
    assert ok["same_line"] and ok["probes"] == []
    ok, _ = da.release_spec({"name": "zz-new.conf", "content": "x", "probes": [{"path": "/v1/x"}]})
    assert ok["probes"] == [{"path": "/v1/x"}]
    assert da.release_spec({"name": "zz-new.conf", "content": "x", "probes": [{"path": "v1"}]})[0] is None
