"""Draining the host broker before a restart (openspec harmony-drain-restart, scope broker).

2026-12-02: a FLUX painting's round 3 got "Harmony admission unavailable": a hostd restart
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
    broker = _Broker(grant_after=10 ** 9)          # this admission waits for room
    c = _client(monkeypatch, broker)
    waiting = threading.Thread(target=lambda: c.post("/admit", json={**BODY, "wait_s": 0.6}))
    waiting.start()
    for _ in range(100):
        if c.get("/harmony/admissions").json()["in_progress"] == 1:
            break
        time.sleep(0.01)
    d = c.post("/harmony/drain", json={"reason": "test", "deadline_s": 30}).json()
    assert d["state"] == "fencing" and d["in_progress"] == 1
    fenced = c.post("/admit", json=BODY).json()
    assert fenced["granted"] is False and fenced["retry_after_s"] and fenced["draining"]
    waiting.join(5)
    assert c.get(f"/harmony/drain/{d['drain_id']}").json()["state"] == "drained"


def test_a_drain_past_its_deadline_times_out_and_lifts_the_fence(monkeypatch):
    broker = _Broker(grant_after=10 ** 9)
    c = _client(monkeypatch, broker)
    t = threading.Thread(target=lambda: c.post("/admit", json={**BODY, "wait_s": 1.0}))
    t.start()
    for _ in range(100):
        if c.get("/harmony/admissions").json()["in_progress"] == 1:
            break
        time.sleep(0.01)
    d = c.post("/harmony/drain", json={"deadline_s": 0.1}).json()
    time.sleep(0.2)
    assert c.get(f"/harmony/drain/{d['drain_id']}").json()["state"] == "timeout"
    assert "draining" not in c.post("/admit", json=BODY).json()
    t.join(5)


def test_safe_restart_drains_the_broker_before_it_restarts_it(monkeypatch):
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "safe_restart_under_test",
        Path(__file__).resolve().parents[1] / "examples" / "harmony-llm" / "safe_restart.py")
    sr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sr)
    calls = []
    states = iter(["fencing", "fencing", "drained"])
    monkeypatch.setattr(sr, "_post", lambda b, p, body, t: calls.append(("post", p)) or
                        {"drain_id": "d1", "state": "fencing", "in_progress": 1})
    monkeypatch.setattr(sr, "_get", lambda b, p, t: {"drain_id": "d1", "state": next(states),
                                                     "in_progress": 1}
                        if p.startswith("/harmony/drain/") else {"in_progress": 0})
    ran = []
    monkeypatch.setattr(sr.subprocess, "run", lambda cmd: ran.append(cmd) or
                        type("R", (), {"returncode": 0})())
    assert sr.main(["--broker", "http://b", "--wait-s", "5", "--poll-s", "0"]) == 0
    assert calls == [("post", "/harmony/drain")]
    assert ran == [["sudo", "-n", "systemctl", "restart", "livestack-hostd"]]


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
