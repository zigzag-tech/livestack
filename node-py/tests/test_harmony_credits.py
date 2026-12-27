import json
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples/harmony-llm"))
from credits import HAIKU, LUNA, Ledger, candidates, create_app, events


class CreditsTest(unittest.TestCase):
    def test_routing(self):
        chat = {"model": "require:class=llm,aa_index>=20"}
        self.assertEqual(list(candidates(chat)), [(LUNA, "xhigh"), (HAIKU, "high")])
        self.assertEqual(list(candidates(dict(chat, tools=[{"type": "function"}]))),
                         [(HAIKU, "high")])
        for clause in ("locality=local", "aa_index>=27", "thinking_off=true"):
            self.assertEqual(list(candidates({"model": "require:class=llm," + clause})), [])
        self.assertEqual(list(candidates({"model": "local"})), [])
        self.assertEqual(next(candidates({"model": "require:class=llm,context_len=[131072,]"})),
                         (LUNA, "high"))

    def test_concurrent_reservations_and_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "usage.sqlite")
            with ThreadPoolExecutor(4) as pool:
                results = list(pool.map(lambda _: ledger.reserve("2026-12", LUNA, 100000, 1), range(8)))
            self.assertEqual(sum(results), 1)
            ledger.settle("2026-12", LUNA, 100000, dict(prompt_tokens=5, completion_tokens=1))
            self.assertFalse(ledger.reserve("2026-12", LUNA, 99991, 1))
            self.assertTrue(ledger.reserve("2026-12", LUNA, 99990, 1))
            self.assertTrue(ledger.reserve("2026-12", HAIKU, 100000, 1))
            self.assertTrue(ledger.reserve("2027-01", LUNA, 100000, 1))

    def test_disabled_and_auth(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("openai-key", "claude-key"):
                (root / name).write_text("unused")
            tokens = {"a": "a"*40, "b": "b"*40}
            (root / "policy.json").write_text(json.dumps(dict(
                clients=tokens, openai_cents=0, anthropic_cents=0)))
            with TestClient(create_app(root)) as client:
                for token, expected in [("fake", 401), (tokens["a"], 503), (tokens["b"], 503)]:
                    reply = client.post("/v1/chat/completions", headers={"Authorization": "Bearer "+token},
                                        json={"messages": [], "model": "require:class=llm"})
                    self.assertEqual(reply.status_code, expected)

    def test_tool_stream(self):
        chunks = list(events(dict(id="id", model=HAIKU, created=1, usage={},
                                  choices=[dict(finish_reason="tool_calls", message={
                                      "tool_calls": [{"id": "tool1"}]})])))
        self.assertEqual(json.loads(chunks[0][6:])["choices"][0]["delta"]["tool_calls"][0]["index"], 0)
        self.assertEqual(chunks[-1], "data: [DONE]\n\n")
