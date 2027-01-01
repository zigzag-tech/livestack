import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples/yakgrid-llm"))
import credits
from credits import HAIKU, LUNA, Ledger, candidates, create_app, provider_payload
from credit_ledger import Grant, Rolling, price, window
from credit_grant import set_grant

CHAT = {"model": "require:class=llm,aa_index>=20", "messages": [{"role": "user", "content": "test"}]}
PING = {"type": "function", "function": {"name": "ping", "parameters": {"type": "object"}}}


class CreditsTest(unittest.TestCase):
    def test_routing(self):
        self.assertEqual(list(candidates(CHAT)), [LUNA, HAIKU])
        self.assertEqual(list(candidates(dict(CHAT, tools=[PING]))), [HAIKU, LUNA])
        for clause in ("locality=local", "aa_index>=25", "thinking_off=true"):
            self.assertEqual(list(candidates({"model": "require:class=llm," + clause})), [])
        for fields in ({"model": "local"}, {"yakgrid_regions": ["cn"]}, {"grammar": "root ::= x"},
                       {"tools": [{"type": "web_search"}]},
                       {"messages": [{"role": "user", "content": [{"type": "file", "file": {}}]}]}):
            self.assertEqual(list(candidates({**CHAT, **fields})), [])
        self.assertEqual(list(candidates({"model": "require:class=llm,context_len=[131072,]"})),
                         [LUNA, HAIKU])

    def test_luna_tool_history_and_schema(self):
        body = provider_payload(dict(CHAT, tools=[PING], messages=[
            *CHAT["messages"], {"role": "assistant", "tool_calls": [
                {"id": "call_1", "function": {"name": "ping", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": "pong"}],
            response_format={"type": "json_schema", "json_schema": {"name": "record",
                             "schema": {"type": "object"}}}), LUNA, 256)
        self.assertEqual(body["reasoning"], {"effort": "max"})
        self.assertFalse(body["store"])
        self.assertEqual(body["tools"][0]["name"], "ping")
        self.assertEqual(body["input"][-1], {"type": "function_call_output",
                                              "call_id": "call_1", "output": "pong"})
        self.assertEqual(body["text"]["format"]["name"], "record")

    def test_prefill_stays_local_only_on_the_original_request(self):
        original = dict(CHAT, messages=[*CHAT["messages"], {"role": "assistant", "content": "{"}])
        luna = provider_payload(original, LUNA, 4096)
        self.assertEqual(luna["text"]["format"], {"type": "json_object"})
        self.assertEqual(luna["input"][-1]["role"], "user")
        haiku = provider_payload(original, HAIKU, 4096)
        self.assertEqual(haiku["messages"][-1]["role"], "user")
        self.assertEqual(original["messages"][-1], {"role": "assistant", "content": "{"})

    def test_long_context_pricing_and_grant_expiry(self):
        self.assertEqual(price(HAIKU, 100000, 1), 100005)
        self.assertEqual(price(HAIKU, 100001, 1), 500030)
        self.assertEqual(price(LUNA, 272000, 1), 272005)
        self.assertEqual(price(LUNA, 272001, 1), 544010)
        now = datetime(2026, 12, 31, tzinfo=timezone.utc)
        grant = Grant(remaining_cents=120, expires_at=now + timedelta(days=2))
        self.assertEqual(window(grant, now), window(grant, now + timedelta(days=1)))
        self.assertEqual(window(grant, grant.expires_at)[1], 0)

    def test_rolling_allowance_spans_month_end_and_releases_completed_hours_only(self):
        budget = Rolling(rolling_31d_cents=1)
        start = datetime(2026, 12, 31, 23, 50, tzinfo=timezone.utc)

        def period(delta):
            return window(budget, start + delta)[0]

        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "usage.sqlite")
            first = period(timedelta())
            self.assertTrue(ledger.reserve(first, LUNA, 90_000, 1))
            jan = period(timedelta(minutes=12))
            self.assertFalse(ledger.reserve(jan, LUNA, 10_001, 1))
            ledger.settle(first, LUNA, 90_000, dict(prompt_tokens=75_000, completion_tokens=1_000))
            self.assertTrue(ledger.reserve(jan, LUNA, 20_000, 1))
            self.assertFalse(ledger.reserve(period(timedelta(days=31)), LUNA, 1, 1))
            later = period(timedelta(days=31, minutes=11))
            self.assertFalse(ledger.reserve(later, LUNA, 80_001, 1))
            self.assertTrue(ledger.reserve(later, LUNA, 80_000, 1))
            self.assertTrue(ledger.reserve(later, HAIKU, 100_000, 1))
            ledger.settle(later, HAIKU, 100_000, dict(prompt_tokens=0, completion_tokens=0), exhausted=True)
            self.assertFalse(ledger.reserve(period(timedelta(days=31, hours=8)), HAIKU, 1, 1))
            self.assertTrue(ledger.reserve(period(timedelta(days=32, hours=2)), HAIKU, 1, 1))

    def test_rolling_budget_is_atomic_even_if_two_hours_overlap(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Ledger(Path(tmp) / "usage.sqlite")
            with ThreadPoolExecutor(4) as pool:
                hours = ["rolling:2026-12-31T23", "rolling:2027-01-01T00"] * 4
                results = list(pool.map(lambda hour: ledger.reserve(hour, LUNA, 100_000, 1), hours))
            self.assertEqual(sum(results), 1)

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


class TransportTest(unittest.TestCase):
    """Exercise the complete ASGI → SQLite → HTTP path with a loopback request recorder."""
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "openai-key").write_text("luna-test")
        (self.root / "claude-key").write_text("haiku-test")
        self.tokens = {"attune": "a"*40, "overlord": "b"*40}
        self.calls = []
        outer = self

        class Recorder(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-length"])))
                outer.calls.append((self.path, self.headers, request))
                status, body = outer.responses[self.path]
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(body).encode())

        server = ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        for ctx in (patch.object(credits, "ROUTER", base + "/router"),
                    patch.dict(credits.ENDPOINTS, {LUNA: base + "/luna", HAIKU: base + "/haiku"})):
            ctx.start()
            self.addCleanup(ctx.stop)
        self.responses = {"/router": (200, {"model": "qwen"}),
                          "/luna": (429, {"error": {"code": "credit_balance_exhausted"}}),
                          "/haiku": (400, {"error": {"message": "Your credit balance is too low"}})}

    def client(self, openai=0, claude=0):
        (self.root / "policy.json").write_text(json.dumps(dict(
            clients=self.tokens, openai_cents=openai, anthropic_cents=claude)))
        return TestClient(create_app(self.root))

    def post(self, client, name, body=CHAT):
        return client.post("/v1/chat/completions", headers={
            "Authorization": "Bearer "+self.tokens[name], "X-YakGrid-Owner": "owner",
            "X-Request-Id": "id1"}, json=body)

    def test_both_principals_skip_ineligible_budget_before_dispatch(self):
        expired = {"remaining_cents": 100, "expires_at": "2001-01-01T00:00:00Z"}
        with self.client(expired, 1) as client:
            self.assertEqual(client.get("/yakgrid/credits").status_code, 401)
            self.assertEqual(client.post("/v1/chat/completions", json=CHAT).status_code, 401)
            for name in self.tokens:
                reply = self.post(client, name)
                self.assertEqual(reply.headers["x-yakgrid-route"], "local")
                self.assertEqual(reply.json()["model"], "qwen")
        self.assertEqual([p for p, _, _ in self.calls], ["/router", "/router"])
        for _, headers, body in self.calls:
            self.assertNotIn("Authorization", headers)
            self.assertEqual(headers["X-YakGrid-Owner"], "owner")
            self.assertEqual(headers["X-Request-Id"], "id1")
            self.assertEqual(body, CHAT)

    def test_refusals_suppress_repeats_across_clients_and_restarts(self):
        for name in self.tokens:
            with self.client(100, 100) as client:
                self.assertEqual(self.post(client, name).json()["model"], "qwen")
                status = client.get("/yakgrid/credits", headers={"Authorization": "Bearer "+self.tokens[name]})
                self.assertTrue(all(p["exhausted"] for p in status.json()["providers"].values()))
        self.assertEqual([p for p, _, _ in self.calls], ["/luna", "/haiku", "/router", "/router"])
        self.assertEqual(self.calls[0][1]["Authorization"], "Bearer luna-test")
        self.assertEqual(self.calls[1][1]["Authorization"], "Bearer haiku-test")
        self.assertNotIn("X-YakGrid-Owner", self.calls[0][1])
        self.assertNotIn("X-YakGrid-Owner", self.calls[1][1])

    def test_atomic_grant_change_allows_calls_without_restart_or_monthly_reset(self):
        headers = {"Authorization": "Bearer " + self.tokens["attune"]}
        config = self.root / "policy.json"
        with self.client() as client:
            self.assertEqual(self.post(client, "attune").headers["x-yakgrid-route"], "local")
            set_grant(self.root, "openai", 100, "2100-01-16T00:00:00Z")
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)
            data = client.get("/yakgrid/credits", headers=headers).json()
            self.assertEqual(data["source"], "yakgrid_ledger")
            luna = data["providers"][LUNA]
            self.assertEqual(luna["budget_type"], "grant")
            self.assertEqual((luna["effort"], luna["aa_index"]), ("max", 24))
            self.assertEqual(data["providers"][HAIKU]["budget_type"], "disabled")
            self.assertEqual(luna["estimated_remaining_usd"], 1)
            self.assertGreater(luna["minimum_reservation_usd"], 0)
            self.post(client, "overlord")
            self.assertTrue(client.get("/yakgrid/credits", headers=headers).json()["providers"][LUNA]["exhausted"])
            set_grant(self.root, "openai", 0, None)
            set_grant(self.root, "openai", 100, "2100-01-16T08:00:00+08:00")
            self.assertTrue(client.get("/yakgrid/credits", headers=headers).json()["providers"][LUNA]["exhausted"])
            config.write_text(json.dumps(dict(clients=self.tokens, openai_cents="provider", anthropic_cents=0)))
            error = self.post(client, "attune")
            self.assertEqual(error.status_code, 503)
            self.assertNotIn(self.tokens["attune"], error.text)
        self.assertEqual([p for p, _, _ in self.calls], ["/router", "/luna", "/router"])

    def test_grant_update_keeps_other_grants_and_never_prints_a_secret(self):
        config = self.root / "policy.json"
        with self.client(openai=300):
            original = config.read_bytes()
            for cents, expiry in ((-1, None), (100, None), (200, "tomorrow"),
                                  (300, "2001-01-01T00:00:00Z"), (300, "2099-12-22T17:54:05")):
                with self.assertRaises(ValueError) as error:
                    set_grant(self.root, "anthropic", cents, expiry)
                self.assertNotIn(self.tokens["attune"], str(error.exception))
                self.assertEqual(config.read_bytes(), original)
            set_grant(self.root, "anthropic", 250, "2100-01-16T00:00:00+08:00")
            self.assertEqual(credits.read_policy(self.root)[1][HAIKU].remaining_cents, 250)
            set_grant(self.root, "anthropic", 0, None)
            self.assertEqual(json.loads(config.read_bytes()), json.loads(original))

    def test_rolling_policy_carries_the_initial_grant_spend_into_admission(self):
        grant = {"remaining_cents": 50, "expires_at": "2100-01-16T00:00:00Z"}
        with self.client(grant) as client:
            period = window(Grant.model_validate_json(json.dumps(grant)), datetime.now(timezone.utc))[0]
            ledger = Ledger(self.root / "usage.sqlite")
            self.assertTrue(ledger.reserve(period, LUNA, 3_000_000, 50))
            set_grant(self.root, "openai", 50, "rolling-31d")
            for name in self.tokens:
                status = client.get("/yakgrid/credits", headers={"Authorization": "Bearer "+self.tokens[name]})
                luna = status.json()["providers"][LUNA]
                self.assertEqual(luna["budget_type"], "rolling_31d")
                self.assertEqual(luna["budget_usd"], 0.5)
                self.assertEqual(luna["estimated_remaining_usd"], 0.2)
                self.assertEqual(self.post(client, name).headers["x-yakgrid-route"], "local")
            self.assertEqual([p for p, _, _ in self.calls], ["/router", "/router"])

    def test_rate_limit_uses_other_provider_then_skips_cooling_provider(self):
        self.responses["/luna"] = (429, {"error": {"code": "rate_limit_exceeded"}})
        self.responses["/haiku"] = (200, dict(id="chat", model=HAIKU, created=1,
            usage=dict(prompt_tokens=23, completion_tokens=3), choices=[
                dict(message=dict(role="assistant", content="OK"), finish_reason="stop")]))
        with self.client(100, 100) as client:
            for name in self.tokens:
                self.assertEqual(self.post(client, name).headers["x-yakgrid-model"], HAIKU)
            status = client.get("/yakgrid/credits", headers={"Authorization": "Bearer "+self.tokens["attune"]})
            luna = status.json()["providers"][LUNA]
            self.assertGreater(luna["cooldown_seconds"], 0)
            self.assertFalse(luna["exhausted"])
            self.assertEqual(luna["estimated_remaining_usd"], 1)
        self.assertEqual([p for p, _, _ in self.calls], ["/luna", "/haiku", "/haiku"])

    def test_incomplete_output_is_charged_once_and_logs_only_token_counts(self):
        self.responses["/luna"] = (200, dict(id="r", created_at=1, model=LUNA, status="incomplete",
            usage=dict(input_tokens=25, output_tokens=30, total_tokens=55), output=[
                dict(type="message", content=[dict(type="output_text", text="private unfinished reply")])]))
        with self.client(100) as client:
            with self.assertLogs("yakgrid.credits", "WARNING") as logs:
                reply = self.post(client, "attune", dict(CHAT, max_tokens=30))
            self.assertNotIn("private", "\n".join(logs.output))
            self.assertIn("output=30 limit=30", logs.output[0])
            self.assertEqual(reply.headers["x-yakgrid-route"], "local")
            status = client.get("/yakgrid/credits", headers={"Authorization": "Bearer "+self.tokens["overlord"]})
            self.assertEqual(status.json()["providers"][LUNA]["spent_or_reserved_usd"], 0.0000175)
        self.assertEqual([p for p, _, _ in self.calls], ["/luna", "/router"])

    def test_uncertain_charge_is_reserved_across_restarts(self):
        self.responses["/luna"] = (503, {"error": "lost response"})
        for name in self.tokens:
            with self.client(30, 0) as client:
                self.assertEqual(self.post(client, name).headers["x-yakgrid-route"], "local")
        self.assertEqual([p for p, _, _ in self.calls], ["/luna", "/router", "/router"])

    def test_max_effort_tool_stream_skips_local_and_settles_once(self):
        self.responses["/luna"] = (200, dict(id="resp", created_at=1, model=LUNA, status="completed",
            usage=dict(input_tokens=25, output_tokens=10, total_tokens=35), output=[
                dict(type="reasoning"), dict(type="function_call", call_id="call_1", name="ping", arguments="{}")]))
        with self.client(100) as client:
            reply = self.post(client, "overlord", dict(CHAT, tools=[PING], stream=True))
            self.assertEqual(reply.headers["x-yakgrid-route"], "credit")
            self.assertIn("data: [DONE]", reply.text)
            chunk = json.loads(reply.text.splitlines()[0][6:])
            self.assertEqual(chunk["choices"][0]["delta"]["tool_calls"][0]["id"], "call_1")
            status = client.get("/yakgrid/credits", headers={"Authorization": "Bearer "+self.tokens["attune"]})
            self.assertEqual(status.json()["providers"][LUNA]["spent_or_reserved_usd"], 0.0000075)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][2]["reasoning"]["effort"], "max")
