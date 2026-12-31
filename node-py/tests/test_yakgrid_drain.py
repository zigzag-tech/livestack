"""Draining the host broker before a restart (openspec yakgrid-drain-restart, scope broker).

2026-12-02: a FLUX painting's round 3 got "YakGrid admission unavailable": a hostd restart
dropped the admission waiting inside it. A drain fences new admissions (refused with
`retry_after_s`, which callers honour), lets those in progress finish, and reports
`drained`; only then is the broker restarted."""
import threading
import time

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from test_hostd_admit_wait import BODY, _Broker, _client  # noqa: E402


def test_a_drain_waits_for_the_admission_in_progress_and_fences_new_ones(monkeypatch):
    # An admission being planned (one only waiting for room is told to ask again instead).
    broker = _Broker(grant_after=10 ** 9)
    slow = broker.plan_and_apply
    broker.plan_and_apply = lambda reqs, last: (time.sleep(0.6), slow(reqs, last))[1]
    c = _client(monkeypatch, broker)
    waiting = threading.Thread(target=lambda: c.post("/admit", json={**BODY, "wait_s": 0}))
    waiting.start()
    for _ in range(100):
        if c.get("/yakgrid/admissions").json()["in_progress"] == 1:
            break
        time.sleep(0.01)
    d = c.post("/yakgrid/drain", json={"reason": "test", "deadline_s": 30}).json()
    assert d["scope"] == "broker" and d.get("target") is None
    assert d["state"] == "fencing" and d["in_progress"] == 1
    fenced = c.post("/admit", json=BODY).json()
    assert fenced["granted"] is False and fenced["retry_after_s"] and fenced["draining"]
    waiting.join(5)
    assert c.get(f"/yakgrid/drain/{d['drain_id']}").json()["state"] == "drained"


def test_a_drain_past_its_deadline_times_out_and_lifts_the_fence(monkeypatch):
    # An admission being planned (not one waiting for room, which a drain sends to ask again).
    broker = _Broker(grant_after=10 ** 9)
    slow = broker.plan_and_apply
    broker.plan_and_apply = lambda reqs, last: (time.sleep(1.0), slow(reqs, last))[1]
    c = _client(monkeypatch, broker)
    t = threading.Thread(target=lambda: c.post("/admit", json={**BODY, "wait_s": 0}))
    t.start()
    for _ in range(100):
        if c.get("/yakgrid/admissions").json()["in_progress"] == 1:
            break
        time.sleep(0.01)
    d = c.post("/yakgrid/drain", json={"deadline_s": 0.1}).json()
    time.sleep(0.2)
    assert c.get(f"/yakgrid/drain/{d['drain_id']}").json()["state"] == "timeout"
    assert "draining" not in c.post("/admit", json=BODY).json()
    t.join(5)


def test_safe_restart_drains_the_broker_before_it_restarts_it(monkeypatch):
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "safe_restart_under_test",
        Path(__file__).resolve().parents[1] / "examples" / "yakgrid-llm" / "safe_restart.py")
    sr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sr)
    calls = []
    monkeypatch.setattr(sr, "_dependent_services", lambda: {})
    states = iter(["fencing", "fencing", "drained", "drained"])
    monkeypatch.setattr(sr, "_post", lambda b, p, body, t: calls.append(("post", p)) or
                        {"drain_id": "d1", "scope": "broker", "state": "fencing",
                         "in_progress": 1, "reason": body["reason"]})
    monkeypatch.setattr(sr, "_get", lambda b, p, t: {"drain_id": "d1", "state": next(states),
                                                     "in_progress": 1}
                        if p.startswith("/yakgrid/drain/") else {"in_progress": 0, "drains": [], "device_leases": []})
    ran = []
    monkeypatch.setattr(sr.subprocess, "run", lambda cmd: ran.append(cmd) or
                        type("R", (), {"returncode": 0})())
    assert sr.main(["--broker", "http://b", "--wait-s", "5", "--poll-s", "0"]) == 0
    assert calls == [("post", "/yakgrid/drain")]
    assert ran == [["sudo", "-n", "systemctl", "restart", "livestack-hostd"]]



def _safe_restart():
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "safe_restart_under_test",
        Path(__file__).resolve().parents[1] / "examples" / "yakgrid-llm" / "safe_restart.py")
    sr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sr)
    return sr


def test_a_slow_status_read_does_not_end_the_drain_and_a_failed_one_lifts_its_fence(monkeypatch):
    """2026-12-03, xc-tower-ubuntu at load 24: one read timeout ended safe-restart's wait and
    left the broker fenced (every admission refused) for six minutes."""
    import urllib.request
    sr = _safe_restart()
    monkeypatch.setattr(sr, "_post", lambda b, p, body, t: {
        "drain_id": "d1", "scope": "broker", "state": "fencing", "reason": body["reason"]})
    answers = iter([TimeoutError("timed out"), "drained"])

    def get(b, p, t):
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return {"drain_id": "d1", "state": a, "in_progress": 0}
    monkeypatch.setattr(sr, "_get", get)
    deleted = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: deleted.append(req.full_url))
    assert sr.drain_broker("http://b", 5, 0, "t") == (True, "d1") and deleted == []

    def always_slow(b, p, t):
        raise TimeoutError("timed out")
    monkeypatch.setattr(sr, "_get", always_slow)
    ok, why = sr.drain_broker("http://b", 0.05, 0.01, "t")
    assert not ok and "unknown (TimeoutError)" in why
    assert deleted == ["http://b/yakgrid/drain/d1"]           # the fence is lifted


def test_a_drain_post_that_times_out_is_found_by_its_token_and_adopted(monkeypatch):
    sr = _safe_restart()
    opened = {}

    def post(b, p, body, t):
        opened["reason"] = body["reason"]          # the broker opens it, the caller times out
        raise TimeoutError("timed out")
    monkeypatch.setattr(sr, "_post", post)
    monkeypatch.setattr(sr.time, "sleep", lambda s: None)
    monkeypatch.setattr(sr, "_get", lambda b, p, t: {"drains": ["late"]} if p == "/yakgrid/admissions"
                        else {"drain_id": "late", "scope": "broker", "state": "drained", "reason": opened["reason"]})
    assert sr.drain_broker("http://b", 5, 0, "t") == (True, "late")

from test_split_grant_real_need import LearnedNeedTest  # noqa: E402


class FacadeAsksAgainTest(LearnedNeedTest):
    async def test_a_draining_or_restarting_broker_is_asked_again_within_the_window(self):
        import httpx
        import livestack_node.process_node as pn
        pn.GRANT_RETRY_POLL_S = 0.01
        answers = [{"granted": False, "draining": True, "retry_after_s": 0.01},
                   httpx.ConnectError("broker restarting"),
                   {"granted": True, "device_id": "private-host/gpu0",
                    "budget": {"vram_bytes": 9000}}]

        async def admit(unit):
            a = answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return a
        self.node.admit = admit
        token = await self.node.begin("flux")
        self.assertEqual(answers, [])
        self.assertIn("flux", self.node.resident)
        self.node.finish(token)
