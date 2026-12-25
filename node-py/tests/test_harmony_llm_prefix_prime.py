"""A caller's stable prompt part is read once on its own, so later prompts can reuse it.

The fake engine keeps llama-server's rule for a checkpoint-only model: a prompt reuses an earlier one only up to
that one's end (less a little), never from the middle. Through the real proxy.
"""
import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / "examples" / "harmony-llm"


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    import os
    root = tmp_path_factory.mktemp("prime")
    units = root / "units.json"
    units.write_text(json.dumps([
        {"name": "cpp", "engine": "llamacpp", "llamacpp_bin": "/x/llama-server", "gguf": "/x/m.gguf",
         "model": "cpp", "port": 8190, "footprint_gb": 10, "max_model_len": "24576", "attributes": {"class": "llm"}},
        {"name": "blocky", "model": "m/27b", "port": 8189, "footprint_gb": 21, "max_model_len": "24576",
         "attributes": {"class": "llm"}}]))
    os.environ.update({
        "HARMONY_LLM_UNITS_FILE": str(units), "HARMONY_DEMAND_LOG_DIR": str(root / "demand"),
        "HARMONY_UNIT_COSTS_FILE": str(root / "unit-costs.jsonl"), "HARMONY_LLM_WARM_ON_START": "0"})
    spec = importlib.util.spec_from_file_location("harmony_llm_server_prime", ROOT / "server.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["harmony_llm_server_prime"] = module
    try:
        spec.loader.exec_module(module)
    except Exception as e:                      # shared_py/vLLM absent in this venv
        pytest.skip(f"harmony-llm server not importable here: {e}")
    return module


class _Engine(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length") or 0)))
        s = self.server
        s.seen.append(body)
        if s.fail_primes and body.get("max_tokens") == 1:
            self.send_response(500); self.send_header("content-length", "0"); self.end_headers()
            return
        text = "".join(m["content"] for m in body["messages"])
        cached = max((len(p) for p in s.cache if text.startswith(p)), default=0)
        s.cache.append(text)
        out = json.dumps({"choices": [{"message": {"content": "A"}}],
                          "usage": {"prompt_tokens": len(text), "completion_tokens": 1},
                          "timings": {"cache_n": cached, "prompt_n": len(text) - cached}}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


@pytest.fixture()
def engine(srv, monkeypatch):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Engine)
    httpd.seen, httpd.cache, httpd.fail_primes, httpd.rows = [], [], False, []
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setattr(srv, "_base_of", lambda name: f"http://127.0.0.1:{httpd.server_address[1]}")
    for name in ("_held_elsewhere", "_held_on_host"):
        monkeypatch.setattr(srv, name, lambda _n: None)
    monkeypatch.setattr(srv, "_foreign_listener", lambda name: False)
    monkeypatch.setattr(srv.manager, "ensure", lambda *a, **k: None)
    monkeypatch.setattr(srv, "admit", lambda kind, *a, **k: {"kind": kind, "granted": True,
                                                              "device_id": srv.DEVICE_ID_SELF})
    monkeypatch.setattr(srv, "PRIMED", srv._prefix.Primed())
    monkeypatch.setattr(srv.DEMAND, "record", lambda **f: httpd.rows.append(f))
    yield httpd
    httpd.shutdown()


STABLE = "rules 规则 🙂 " * 300


def _ask(srv, tail, unit="cpp", **extra):
    from fastapi.testclient import TestClient
    body = {"model": unit, "max_tokens": 9, "messages": [{"role": "user", "content": STABLE + tail}],
            "harmony_prefix": {"chars": len(STABLE)}, **extra}
    return TestClient(srv.app).post("/v1/chat/completions", json=body)


def test_the_stable_part_is_read_once_and_reused_by_every_later_prompt(srv, engine):
    for tail in ("one " * 200, "two " * 200, "three " * 200):
        assert _ask(srv, tail).status_code == 200
    assert [b["max_tokens"] for b in engine.seen] == [1, 9, 9, 9]
    assert engine.seen[0]["messages"][0]["content"] == STABLE
    assert all("harmony_prefix" not in b for b in engine.seen)            # ours, not the engine's
    assert [r["prefix_state"] for r in engine.rows] == ["primed", "held", "held"]
    assert [r["cached_tokens"] for r in engine.rows] == [len(STABLE)] * 3
    assert engine.rows[0]["computed_tokens"] == len("one " * 200)
    assert "rules" not in json.dumps([r["prefix"] for r in engine.rows])  # a hash, never text


def test_a_prefix_the_engine_dropped_is_primed_again(srv, engine):
    _ask(srv, "one " * 200)
    engine.cache.clear()
    _ask(srv, "two " * 200)                     # held, we thought; the engine reused nothing
    _ask(srv, "three " * 200)
    assert [r["prefix_state"] for r in engine.rows] == ["primed", "held", "primed"]


def test_priming_that_does_not_help_is_not_paid_for_again(srv, engine, monkeypatch):
    class Forgets(list):
        def append(self, _):
            pass
    engine.cache = Forgets()
    for tail in ("one ", "two ", "three "):
        _ask(srv, tail * 200)
    assert [r["prefix_state"] for r in engine.rows] == ["primed", "useless", "useless"]


def test_a_failed_prime_never_costs_the_request(srv, engine):
    engine.fail_primes = True
    assert _ask(srv, "one " * 200).status_code == 200
    assert engine.rows[0]["prefix_state"] == "prime_failed"


def test_a_restarted_engine_holds_nothing(srv, engine, monkeypatch):
    pid = [1]
    monkeypatch.setattr(srv, "_engine_pid", lambda unit: pid[0])
    _ask(srv, "one " * 200)
    pid[0] = 2
    _ask(srv, "two " * 200)
    assert [r["prefix_state"] for r in engine.rows] == ["primed", "primed"]


def test_an_engine_that_reuses_by_block_is_never_primed(srv, engine):
    assert _ask(srv, "one " * 200, unit="blocky").status_code == 200
    assert [b["max_tokens"] for b in engine.seen] == [9]
    assert "harmony_prefix" not in engine.seen[0]


def test_nothing_is_primed_without_a_mark_or_for_a_short_one(srv, engine):
    _ask(srv, "one", harmony_prefix=None)
    _ask(srv, "one", harmony_prefix={"chars": 50})
    _ask(srv, "one", harmony_prefix={"chars": 10 ** 9})
    assert [b["max_tokens"] for b in engine.seen] == [9, 9, 9]


@pytest.mark.parametrize("mark", ["x", {}, {"chars": -1}, {"chars": True}, {"chars": 3000, "message": "0"}])
def test_a_malformed_mark_is_a_400(srv, engine, mark):
    assert _ask(srv, "one", harmony_prefix=mark).status_code == 400
    assert engine.seen == []


def test_handles_are_bounded(srv):
    p = srv._prefix.Primed()
    for i in range(100):
        p.mark("u", 1, str(i), 10)
    assert p.state("u", 1, "0") == "new" and p.state("u", 1, "99") == "held"
    assert len(p._held["u"]) == srv._prefix.MAX_HANDLES
