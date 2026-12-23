"""Regional routing: a view that is TTL'd and a target that validates.

Covers harmony-regional-llm-routing: the routed-request contract (`expect`,
`409 route_stale`, version), the router's one retry, the request id that joins
route and demand records, bounded stale views, region allowances, router mode.
"""
import importlib.util
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1] / "examples" / "harmony-llm"
sys.path.insert(0, str(HERE))

import fleet_route  # noqa: E402
from livestack_node.fleet_auth import AuthError, Principal, effective_regions  # noqa: E402
from livestack_node.fleet_rank import rank  # noqa: E402


# ── pure pieces ───────────────────────────────────────────────────────────

def test_the_routed_header_round_trips_and_a_bare_id_is_a_cold_v1_route():
    h = fleet_route.format_routed("lappy", "warm")
    assert h == "lappy;expect=warm;v=1"
    r = fleet_route.parse_routed(h)
    assert (r.router_id, r.expect, r.version) == ("lappy", "warm", 1)
    old = fleet_route.parse_routed("node-a")
    assert (old.router_id, old.expect, old.version) == ("node-a", "cold", 1)
    assert fleet_route.parse_routed(None) is None
    assert fleet_route.parse_routed("a;expect=lukewarm;v=x").expect == "cold"


def _node(host, region, resident, peer_port=8188):
    return {"peer": f"http://{host}:{peer_port}/livestack", "state": "fresh",
            "ready": resident, "kinds": ["llm"], "region": region,
            "detail": "resident" if resident else "no unit resident",
            "units": [{"kind": "llm_a", "resident": resident,
                       "attributes": {"class": "llm", "params_b": 27}}]}


def _view(*nodes, links=None):
    hosts = {}
    for n in nodes:
        h = n["peer"].split("//")[1].split(":")[0]
        hosts.setdefault(h, {"nodes": [], "links": (links or {}).get(h, {})})["nodes"].append(n)
    return {"generated_at": time.time(), "hosts": hosts}


def test_a_cn_entry_ranks_a_cn_target_first_even_when_the_broker_sits_in_na():
    view = _view(_node("na-gpu", "na", True), _node("cn-gpu", "cn", True),
                 links={"na-gpu": {"cn-gpu": 250.0}, "cn-gpu": {"na-gpu": 250.0}})
    _t, rec = fleet_route.choose(view, {"class": "llm"}, [], "http://cn-router:8188",
                                 vantage="region:cn")
    assert rec["vantage"] == "region:cn"
    assert rec["chosen"] == "http://cn-gpu:8188"
    assert [t["target_id"] for t in rec["targets"]][0] == "http://cn-gpu:8188"
    _t, rec = fleet_route.choose(view, {"class": "llm"}, [], "http://na-router:8188",
                                 vantage="region:na")
    assert rec["chosen"] == "http://na-gpu:8188"


@pytest.mark.parametrize("other_warm", [False, True])
def test_regional_trial_route_prices_the_model_requested_and_records_its_refusal(other_warm):
    # The route record on a fixed fleet view lets us force exactly one byte
    # of shortfall without consuming a device or displacing speech.
    n = _node("trial-gpu", "na", other_warm)
    n.update(device_mem={"free": 12_700_000_000}, device_id="card", units=[
        {"kind": "other", "resident": other_warm, "priority": 150,
         "attributes": {"class": "llm", "trial": True, "family": "other"},
         "footprint": {"vram_bytes": 22_500_000_000}},
        {"kind": "requested", "resident": False, "priority": 150,
         "attributes": {"class": "llm", "trial": True, "family": "bench"},
         "footprint": {"vram_bytes": 9_100_000_000}},
    ])
    need = {"class": "llm", "trial": True, "family": "bench"}

    def choose():
        return fleet_route.choose(_view(n), need, [], "http://na-router:8188", vantage="region:na")

    target, route = choose()
    assert target == route["chosen"] == "http://trial-gpu:8188"
    assert route["expect"] == "cold" and route["filtered"] == []
    n["device_mem"]["free"] = 9_099_999_999
    target, route = choose()
    assert target is route["chosen"] is None
    rejected, = route["filtered"]
    assert "9.1 GB for requested" in rejected["reason"]
    n["device_mem"]["free"] += 1
    assert choose()[1]["expect"] == "cold"
    n["ready"] = n["units"][1]["resident"] = True
    assert choose()[1]["expect"] == "warm"


def test_expect_says_whether_the_chosen_target_was_warm_in_the_ranking():
    warm = _view(_node("g", "na", True))
    cold = _view(_node("g", "na", False))
    assert fleet_route.choose(warm, {"class": "llm"}, [], "http://x:1")[1]["expect"] == "warm"
    assert fleet_route.choose(cold, {"class": "llm"}, [], "http://x:1")[1]["expect"] == "cold"


def test_a_preference_does_not_turn_a_cold_target_warm():
    # The ranker prefixes "preference=…; " to a reason when the caller sent a
    # prefer clause; a cold target routed warm is refused route_stale everywhere.
    speed = [{"metric": "llm.decode_tok_s", "direction": "max"}]
    cold = _view(_node("g", "na", False))
    assert fleet_route.choose(cold, {"class": "llm"}, speed, "http://x:1")[1]["expect"] == "cold"
    warm = _view(_node("g", "na", True))
    assert fleet_route.choose(warm, {"class": "llm"}, speed, "http://x:1")[1]["expect"] == "warm"


def test_the_record_names_regions_and_filters_a_forbidden_warm_node():
    view = _view(_node("na-gpu", "na", True), _node("cn-gpu", "cn", False))
    tgt, rec = fleet_route.choose(view, {"class": "llm"}, [], "http://x:1", regions=["cn"])
    assert tgt == "http://cn-gpu:8188" and rec["regions"] == ["cn"] and rec["expect"] == "cold"
    assert any("region na" in f["reason"] for f in rec["filtered"])


def test_choose_can_exclude_a_target_that_already_refused():
    view = _view(_node("a", "na", True), _node("b", "na", True))
    first, _ = fleet_route.choose(view, {"class": "llm"}, [], "http://x:1")
    second, _ = fleet_route.choose(view, {"class": "llm"}, [], "http://x:1", exclude=[first])
    assert second and second != first


def test_a_stale_view_stands_in_only_up_to_the_bound(monkeypatch):
    url = "http://fleet.invalid:8801"
    view = _view(_node("g", "na", True))
    fleet_route._cache.clear()
    fleet_route._cache[url] = (time.time() - 60, view)       # older than the TTL, fresh enough to trust
    monkeypatch.setattr(fleet_route.httpx, "get", lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    assert fleet_route.fleet_view(url, stale_max_s=300) is view
    assert 59 < fleet_route.view_age_s(url) < 70
    assert fleet_route.fleet_view(url, stale_max_s=30) is None   # beyond the bound: local only
    fleet_route._cache.clear()


def test_mark_cold_drops_a_target_from_the_cached_view_until_refresh():
    url = "http://fleet.invalid:8802"
    fleet_route._cache.clear()
    fleet_route._cache[url] = (time.time(), _view(_node("g", "na", True)))
    fleet_route.mark_cold(url, "http://g:8188")
    assert fleet_route.choose(fleet_route.fleet_view(url), {"class": "llm"}, [],
                              "http://x:1")[1]["expect"] == "cold"
    fleet_route._cache.clear()


def test_wants_fleet_route_names_its_trigger():
    speed = [{"metric": "llm.decode_tok_s", "direction": "max"}]
    assert fleet_route.wants_fleet_route(speed, {}) == "speed"
    assert fleet_route.wants_fleet_route([], {}) is None
    assert fleet_route.wants_fleet_route([], {}, no_warm_local=True) == "no_warm_local"
    assert fleet_route.wants_fleet_route([], {}, no_warm_local=True, saturated=True) == "saturated"
    assert fleet_route.wants_fleet_route([], {fleet_route.ROUTED_HEADER: "x"}, saturated=True) is None
    assert fleet_route.wants_fleet_route(speed, {fleet_route.ROUTED_HEADER: "x"}) is None


def test_a_principal_allowance_can_be_narrowed_never_widened():
    p = Principal(name="hub", owner="o", regions=frozenset({"na", "cn"}))
    assert effective_regions(p, None) == (["cn", "na"], "principal")
    assert effective_regions(p, ["na"]) == (["na"], "request")
    assert effective_regions(p, "NA, cn") == (["cn", "na"], "request")
    with pytest.raises(AuthError) as e:
        effective_regions(p, ["eu"])
    assert e.value.status == 403 and "eu" in e.value.detail and "cn/na" in e.value.detail
    free = Principal(name="open", owner="o")
    assert effective_regions(free, None) == (None, "none")
    assert effective_regions(free, ["eu"]) == (["eu"], "request")
    assert effective_regions(None, None) == (None, "none")


def test_principal_regions_load_from_the_token_table():
    from livestack_node.fleet_auth import load_principals
    tbl = load_principals(json.dumps({
        "a" * 20: {"name": "hub", "owner": "hub", "regions": ["NA"]},
        "b" * 20: {"name": "bad", "owner": "bad", "regions": []}}))
    assert tbl["a" * 20].regions == frozenset({"na"})
    assert "b" * 20 not in tbl          # an empty list would silently mean "everywhere"


# ── a fake serving node ───────────────────────────────────────────────────

class _Target:
    """A stand-in serving node: answers with `script` per request, records what
    it was sent."""

    def __init__(self, script, on_request=None, headers=None):
        self.script, self.got = list(script), []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                if on_request:
                    on_request()
                n = int(self.headers.get("content-length") or 0)
                outer.got.append({"body": json.loads(self.rfile.read(n) or b"{}"),
                                  "routed": self.headers.get("x-harmony-routed"),
                                  "rid": self.headers.get("x-request-id"),
                                  "auth": self.headers.get("authorization")})
                step = outer.script.pop(0) if outer.script else ("200", {"ok": 1})
                code, payload = step
                if code == "drop":
                    self.connection.close()
                    return
                out = json.dumps(payload).encode()
                self.send_response(int(code))
                self.send_header("content-type", "application/json")
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("content-length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def node(self, region="na", resident=True):
        n = _node("127.0.0.1", region, resident, self.srv.server_address[1])
        return n

    def close(self):
        self.srv.shutdown()


STALE = ("409", {"error": "route_stale", "reason": "not_resident"})


def _run(coro):
    import asyncio
    return asyncio.run(coro)


def _send(first, rechoose, attempts, **kw):
    return fleet_route.send_routed(
        first=first, rechoose=rechoose, router_id="r1", request_id="rid-1", method="POST",
        path="chat/completions", body=b'{"model":"require:class=llm"}',
        headers={"authorization": "Bearer caller"}, params={}, timeout=5.0,
        attempts=attempts, **kw)


def test_a_stale_route_is_retried_once_on_the_next_target():
    a, b = _Target([STALE]), _Target([("200", {"ok": 1})])
    try:
        async def go():
            attempts = []
            resp, client = await _send((a.base, "warm"), lambda tried: (b.base, "warm"), attempts)
            body = await resp.aread()
            await resp.aclose()
            await client.aclose()
            return resp.status_code, json.loads(body), attempts
        status, body, attempts = _run(go())
        assert status == 200 and body == {"ok": 1}
        assert [x["result"] for x in attempts] == ["route_stale/not_resident", "ok"]
        # The header the contract defines, the caller's own credentials, one id.
        assert a.got[0]["routed"] == "r1;expect=warm;v=1" == b.got[0]["routed"]
        assert a.got[0]["rid"] == b.got[0]["rid"] == "rid-1"
        assert a.got[0]["auth"] == "Bearer caller"
    finally:
        a.close(), b.close()


def test_a_stale_warm_route_with_no_other_target_is_sent_cold_to_the_same_target():
    # zz-whitby 2026-12-02: the view still showed flash_next warm on a node that had
    # just restarted; it answered route_stale/not_resident, nothing else could serve,
    # and the caller got route_failed in 3 s. The node is up: let it load.
    a = _Target([STALE, ("200", {"ok": 1})])
    try:
        async def go():
            attempts = []
            resp, client = await _send((a.base, "warm"), lambda tried: (None, "cold"), attempts)
            body = await resp.aread()
            await resp.aclose()
            await client.aclose()
            return resp.status_code, json.loads(body), attempts
        status, body, attempts = _run(go())
        assert status == 200 and body == {"ok": 1}
        assert [(x["expect"], x["result"]) for x in attempts] == [
            ("warm", "route_stale/not_resident"), ("cold", "ok")]
        assert [g["routed"] for g in a.got] == ["r1;expect=warm;v=1", "r1;expect=cold;v=1"]
    finally:
        a.close()


def test_a_passed_pooled_client_carries_the_retry_and_is_left_open():
    import httpx
    a, b = _Target([STALE]), _Target([("200", {"ok": 1})])
    try:
        async def go():
            async with httpx.AsyncClient() as pooled:
                attempts = []
                resp, client = await _send((a.base, "warm"), lambda tried: (b.base, "warm"),
                                           attempts, client=pooled)
                body = await resp.aread()
                await resp.aclose()
                assert client is pooled and not pooled.is_closed
                return json.loads(body), attempts
        body, attempts = _run(go())
        assert body == {"ok": 1}
        assert [x["result"] for x in attempts] == ["route_stale/not_resident", "ok"]
        assert b.got[0]["routed"] == "r1;expect=warm;v=1"
    finally:
        a.close(), b.close()


def test_queue_refusal_is_final_without_cold_retry():
    a, b = _Target([("429", {"detail": {"error": "wait_budget_exceeded"}})]), _Target([("200", {"ok": 1})])
    try:
        async def go():
            attempts = []
            resp, client = await _send((a.base, "warm"), lambda tried: (b.base, "cold"), attempts)
            assert resp.status_code == 429
            await resp.aclose()
            await client.aclose()
            assert attempts == [{"target": a.base, "expect": "warm", "result": "429"}]
        _run(go())
        assert len(a.got) == 1 and b.got == []
    finally:
        a.close(), b.close()


def test_a_connection_failure_before_the_response_is_retried():
    a, b = _Target([("drop", None)]), _Target([("200", {"ok": 1})])
    try:
        async def go():
            attempts = []
            resp, client = await _send((a.base, "cold"), lambda tried: (b.base, "cold"), attempts)
            await resp.aclose()
            await client.aclose()
            return attempts
        attempts = _run(go())
        assert attempts[0]["result"] and attempts[0]["result"] != "ok" and attempts[1]["result"] == "ok"
    finally:
        a.close(), b.close()


SATURATED = ("409", {"error": "route_stale", "reason": "saturated"})


def test_when_every_target_is_merely_busy_the_last_attempt_queues_cold():
    """Warm-routed requests never queue; if both targets refuse for saturation the
    request is handed cold to the first target (which may queue), not failed."""
    a, b = _Target([SATURATED, ("200", {"ok": 1})]), _Target([SATURATED])
    try:
        async def go():
            attempts = []
            resp, client = await _send((a.base, "warm"), lambda tried: (b.base, "warm"), attempts)
            await resp.aread(); await resp.aclose(); await client.aclose()
            return resp.status_code, attempts
        status, attempts = _run(go())
        assert status == 200
        assert [x["result"] for x in attempts] == ["route_stale/saturated", "route_stale/saturated", "ok"]
        assert attempts[-1]["expect"] == "cold" and attempts[-1]["target"] == a.base
        assert a.got[-1]["routed"].endswith("expect=cold;v=1")
    finally:
        a.close(), b.close()


def test_a_non_saturation_refusal_is_not_retried_cold():
    a, b = _Target([STALE]), _Target([SATURATED])
    try:
        async def go():
            with pytest.raises(fleet_route.RouteFailed) as e:
                await _send((a.base, "warm"), lambda tried: (b.base, "warm"), [])
            return e.value
        assert len(_run(go()).attempts) == 2 and len(a.got) == 1
    finally:
        a.close(), b.close()


def test_nothing_to_retry_onto_is_a_failure_not_a_replay():
    a = _Target([STALE, STALE])
    try:
        async def go():
            with pytest.raises(fleet_route.RouteFailed) as e:
                await _send((a.base, "warm"), lambda tried: (None, "cold"), [])
            return e.value
        assert _run(go()).status == 503
        # The stale warm target is offered the request once more, cold (it is up and
        # may load), and refuses again: still a failure, never a replay.
        assert [g["routed"] for g in a.got] == ["r1;expect=warm;v=1", "r1;expect=cold;v=1"]
    finally:
        a.close()


def test_not_resident_drops_the_target_from_the_cached_view():
    a, b = _Target([STALE]), _Target([])
    url = "http://fleet.invalid:8803"
    try:
        fleet_route._cache.clear()
        fleet_route._cache[url] = (time.time(), _view(a.node()))
        async def go():
            resp, client = await _send((a.base, "warm"), lambda tried: (b.base, "warm"), [],
                                       on_stale=lambda t: fleet_route.mark_cold(url, t))
            await resp.aclose()
            await client.aclose()
        _run(go())
        assert fleet_route.choose(fleet_route.fleet_view(url), {"class": "llm"}, [],
                                  "http://x:1")[1]["expect"] == "cold"
    finally:
        fleet_route._cache.clear()
        a.close(), b.close()


def test_a_contract_mismatch_409_is_handed_back_not_retried():
    a = _Target([("409", {"error": "route_contract", "router_version": 9, "supported": 1})])
    try:
        async def go():
            attempts = []
            resp, client = await _send((a.base, "warm"), lambda tried: ("http://nope", "warm"), attempts)
            raw = await resp.aread()
            await resp.aclose()
            await client.aclose()
            return resp.status_code, json.loads(raw)
        status, body = _run(go())
        assert status == 409 and body["error"] == "route_contract"
        assert len(a.got) == 1
    finally:
        a.close()


# ── the serving node and the request path ─────────────────────────────────

@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    import os
    root = tmp_path_factory.mktemp("regional")
    units = root / "units.json"
    units.write_text(json.dumps([
        {"name": "llm_title", "model": "m/27b", "port": 8189, "footprint_gb": 21,
         "max_model_len": "24576", "default": True,
         "attributes": {"class": "llm", "params_b": 27, "context_len": 24576}},
        {"name": "flash_next", "model": "m/125b", "port": 8191, "footprint_gb": 21,
         "engine": "strata",
         "attributes": {"class": "llm", "params_b": 125, "context_len": 131072}},
    ]))
    os.environ.update({
        "HARMONY_LLM_UNITS_FILE": str(units),
        "HARMONY_UNIT_COSTS_FILE": str(root / "unit-costs.jsonl"),
        "HARMONY_LLM_WARM_ON_START": "0",
    })
    spec = importlib.util.spec_from_file_location("harmony_llm_server_regional", HERE / "server.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["harmony_llm_server_regional"] = module
    try:
        spec.loader.exec_module(module)
    except Exception as e:
        pytest.skip(f"harmony-llm server not importable here: {e}")
    return module


class _Demand:
    enabled = True
    path = "/dev/null"

    def __init__(self):
        self.rows = []

    def record(self, **f):
        self.rows.append(f)


@pytest.fixture
def node(srv, monkeypatch):
    """The node with nothing resident, no broker, and every way of loading
    recorded: a test asserts a load or an admission did NOT happen."""
    calls = {"admit": 0, "ensure": 0, "health": 0}

    def admit(*a, **k):
        calls["admit"] += 1
        return {"kind": "llm_title", "granted": False, "reason": "test: refused"}

    monkeypatch.setattr(srv, "admit", admit)
    monkeypatch.setattr(srv.manager, "ensure", lambda u: calls.__setitem__("ensure", calls["ensure"] + 1))
    monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: set()))
    monkeypatch.setattr(srv, "_foreign_listener", lambda name: False)
    monkeypatch.setattr(srv, "_held_elsewhere", lambda name: None)
    monkeypatch.setattr(srv, "FLEET_URL", "")
    monkeypatch.setattr(srv, "_request_principal", lambda request: None)
    demand = _Demand()
    monkeypatch.setattr(srv, "DEMAND", demand)
    calls["demand"] = demand.rows
    routes = _Demand()
    monkeypatch.setattr(srv, "ROUTES", routes)
    calls["routes"] = routes.rows
    return calls


def _client(srv):
    from fastapi.testclient import TestClient
    return TestClient(srv.app)


def _chat(client, headers=None, **extra):
    body = {"model": "require:class=llm,params_b>=20",
            "messages": [{"role": "user", "content": "x"}], **extra}
    return client.post("/v1/chat/completions", json=body, headers=headers or {})


WARM = {"x-harmony-routed": "lappy;expect=warm;v=1"}


def test_a_warm_routed_request_for_a_unit_that_is_gone_is_refused_not_loaded(srv, node):
    with _client(srv) as c:
        r = _chat(c, WARM)
    assert r.status_code == 409
    assert r.json()["error"] == "route_stale" and r.json()["reason"] == "not_resident"
    assert node["admit"] == 0 and node["ensure"] == 0        # nothing admitted, nothing loaded
    row = node["demand"][-1]
    assert row["outcome"] == "route_stale" and row["route_stale"] == "not_resident"
    assert row["routed_by"] == "lappy" and row["request_id"]


def test_a_cold_or_unmarked_request_still_admits_as_before(srv, node):
    with _client(srv) as c:
        r = _chat(c, {"x-harmony-routed": "lappy;expect=cold;v=1"})
        r2 = _chat(c)
    assert r.status_code == r2.status_code == 503
    assert node["admit"] == 2                                  # today's behaviour: ask the broker


def test_a_resident_unit_that_no_longer_meets_the_requirement_is_unsatisfied(srv, node, monkeypatch):
    monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: {"llm_title"}))
    monkeypatch.setattr(srv, "_vllm_up", lambda timeout=2.0, name="": True)
    with _client(srv) as c:
        r = _chat(c, WARM, model="require:class=llm,params_b>=300")
    assert r.status_code == 409 and r.json()["reason"] == "unsatisfied"
    assert node["admit"] == 0 and node["ensure"] == 0


def test_a_saturated_unit_with_zero_wait_budget_gets_final_admission_refusal(srv, node, monkeypatch):
    monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: {"llm_title"}))
    monkeypatch.setattr(srv, "_vllm_up", lambda timeout=2.0, name="": True)
    from unit_queue import Queues
    monkeypatch.setattr(srv, "_QUEUES", Queues())
    slots = [srv._QUEUES.try_acquire("llm_title", srv._max_concurrent("llm_title"))
             for _ in range(srv._max_concurrent("llm_title"))]
    try:
        with _client(srv) as c:
            r = c.post("/v1/chat/completions", headers=WARM,
                       json={"model": "local", "harmony_max_wait_s": 0,
                             "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 429
        assert r.json()["detail"]["error"] == "wait_budget_exceeded"
        assert node["admit"] == 0 and node["ensure"] == 0
    finally:
        for slot in slots: slot.release()


def test_a_warm_routed_request_is_served_by_the_resident_unit(srv, node, monkeypatch):
    t = _Target([("200", {"choices": [{"message": {"content": "hi"}}]})])
    try:
        monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: {"llm_title"}))
        monkeypatch.setattr(srv, "_vllm_up", lambda timeout=2.0, name="": True)
        monkeypatch.setattr(srv, "_base_of", lambda name: t.base)
        with _client(srv) as c:
            r = _chat(c, {**WARM, "x-request-id": "rid-42"})
        assert r.status_code == 200
        assert node["admit"] == 0
        assert t.got[0]["rid"] == "rid-42"
        row = node["demand"][-1]
        assert row["outcome"] == "ok" and row["request_id"] == "rid-42" and row["routed_by"] == "lappy"
        assert row["shortcut"] == "warm-routed"
    finally:
        t.close()


def test_the_unit_is_pinned_against_eviction_while_a_warm_request_holds_it(srv, node, monkeypatch):
    seen = {}
    unit = srv.manager.units["llm_title"]
    t = _Target([("200", {"ok": 1})], on_request=lambda: seen.update(
        busy=unit.busy, in_flight=srv._QUEUES.status("llm_title", 1)["in_flight"]))
    try:
        monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: {"llm_title"}))
        monkeypatch.setattr(srv, "_vllm_up", lambda timeout=2.0, name="": True)
        monkeypatch.setattr(srv, "_base_of", lambda name: t.base)
        with _client(srv) as c:
            assert _chat(c, WARM).status_code == 200
        assert seen == {"busy": True, "in_flight": 1}     # held, and counted, while it ran
        assert srv._QUEUES.status("llm_title", 1)["in_flight"] == 0   # and given back
    finally:
        t.close()


def test_a_router_speaking_a_newer_contract_is_refused_naming_both_versions(srv, node):
    with _client(srv) as c:
        r = _chat(c, {"x-harmony-routed": "lappy;expect=warm;v=9"})
    assert r.status_code == 409
    assert r.json() == {"error": "route_contract", "router_version": 9, "supported": 1}
    assert node["admit"] == 0


def test_a_request_id_is_minted_once_and_kept_when_given(srv, node):
    with _client(srv) as c:
        _chat(c)
        _chat(c, {"x-request-id": "mine"})
    ids = [r["request_id"] for r in node["demand"]]
    assert ids[1] == "mine" and ids[0] and ids[0] != "mine"


# ── routing from a node with nothing warm ─────────────────────────────────

def _fleet_with(target):
    return {"generated_at": time.time(), "hosts": {"far": {"nodes": [target.node("na", True)]}}}


def test_an_indifferent_request_with_nothing_warm_here_goes_to_a_warm_peer(srv, node, monkeypatch):
    t = _Target([("200", {"ok": 1})])
    try:
        monkeypatch.setattr(srv, "FLEET_URL", "http://fleet.invalid:8801")
        monkeypatch.setattr(srv, "_fleet_view", lambda url: _fleet_with(t))
        with _client(srv) as c:
            r = _chat(c)
        assert r.status_code == 200
        assert node["admit"] == 0 and node["ensure"] == 0        # no local load
        got = t.got[0]
        assert got["routed"].endswith(";expect=warm;v=1")
        assert got["body"]["model"] == "require:class=llm,params_b>=20"   # as asked
        rec = node["routes"][-1]["fleet_route"]
        assert rec["trigger"] == "no_warm_local" and rec["expect"] == "warm"
        assert rec["request_id"] == got["rid"] == node["routes"][-1]["request_id"]
        assert rec["attempts"] == [{"target": t.base, "expect": "warm", "result": "ok"}]
        assert "view_age_s" in rec and "view_stale" in rec
    finally:
        t.close()


SERVED_BY = "x-harmony-served-by"


def test_an_answer_from_this_nodes_engine_names_this_host(srv, node, monkeypatch):
    # The engine's own word is not taken: only this node knows which host it is.
    t = _Target([("200", {"ok": 1})], headers={SERVED_BY: "somewhere-else"})
    try:
        monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: {"llm_title"}))
        monkeypatch.setattr(srv, "_vllm_up", lambda timeout=2.0, name="": True)
        monkeypatch.setattr(srv, "_base_of", lambda name: t.base)
        with _client(srv) as c:
            r = _chat(c, WARM)
        assert r.status_code == 200 and r.headers.get_list(SERVED_BY) == [srv.HOST_ID]
    finally:
        t.close()


@pytest.mark.parametrize("said,expected", [({SERVED_BY: "really-served"}, "really-served"), ({}, "far")])
def test_a_relayed_answer_names_the_host_that_served_it(srv, node, monkeypatch, said, expected):
    # What the serving node said; else, routed warm to an older node, the view's name for it.
    t = _Target([("200", {"ok": 1})], headers=said)
    try:
        monkeypatch.setattr(srv, "FLEET_URL", "http://fleet.invalid:8801")
        monkeypatch.setattr(srv, "_fleet_view", lambda url: _fleet_with(t))
        with _client(srv) as c:
            r = _chat(c)
        assert r.status_code == 200 and r.headers.get_list(SERVED_BY) == [expected]
    finally:
        t.close()


def test_no_host_is_claimed_when_an_older_node_may_itself_have_relayed():
    view = {"hosts": {"far": {"nodes": [{"peer": "http://t:1/livestack"}]}}}
    cold = [{"target": "http://t:1", "expect": "cold", "result": "ok"}]
    warm = [{"target": "http://t:1", "expect": "warm", "result": "ok"}]
    assert fleet_route.served_by("me", True, None, cold, view) is None
    assert fleet_route.served_by("me", True, None, [], view) is None            # a same-host peer
    assert fleet_route.served_by("me", True, None, warm, {"hosts": {}}) is None  # not in the view
    assert fleet_route.served_by("me", True, None, cold + warm, view) == "far"   # the last attempt answered
    assert fleet_route.served_by("me", True, "x", cold, view) == "x"
    assert fleet_route.served_by("me", False, "x", [], None) == "me"


def _unit_node(target, kind, attributes, resident=True):
    """A fleet row for `target` hosting one unit named `kind`."""
    n = target.node("na", resident)
    n["units"] = [{"kind": kind, "resident": resident, "attributes": attributes}]
    return n


def test_a_caller_that_named_a_unit_is_not_routed_to_another_model(srv, node, monkeypatch):
    """Named is named: a warm node holding a DIFFERENT model (another unit name,
    other attributes) is never a destination; the node admits its own load."""
    t = _Target([("200", {"ok": 1})])
    try:
        monkeypatch.setattr(srv, "FLEET_URL", "http://fleet.invalid:8801")
        other = _unit_node(t, "flash_next", {"class": "llm", "params_b": 125,
                                             "context_len": 131072})
        monkeypatch.setattr(srv, "_fleet_view", lambda url: {
            "generated_at": time.time(), "hosts": {"far": {"nodes": [other]}}})
        with _client(srv) as c:
            r = c.post("/v1/chat/completions", json={"model": "llm_title", "messages": [
                {"role": "user", "content": "x"}]})
        assert r.status_code == 503 and node["admit"] == 1     # its own admission, not a detour
        assert t.got == []
    finally:
        t.close()


def test_a_named_unit_warm_elsewhere_is_used_instead_of_a_cold_copy_here(srv, node, monkeypatch):
    """2026-11-03 node-a: `local` (default flash_next) cold-loaded a
    45 GB-RAM copy here while node-g held flash_next warm. The same unit,
    warm elsewhere, serves it; `local` is sent as that unit's name, because on
    the receiver `local` means ITS default."""
    t = _Target([("200", {"ok": 1})])
    try:
        monkeypatch.setattr(srv, "FLEET_URL", "http://fleet.invalid:8801")
        # As a real node publishes it: launch-derived attributes included, and
        # its own capacity (max_concurrent), which is not identity.
        same = _unit_node(t, "llm_title", {"class": "llm", "params_b": 27,
                                           "context_len": 24576, "thinking": False,
                                           "tools": False, "max_concurrent": 3})
        monkeypatch.setattr(srv, "_fleet_view", lambda url: {
            "generated_at": time.time(), "hosts": {"far": {"nodes": [same]}}})
        with _client(srv) as c:
            r = c.post("/v1/chat/completions", json={"model": "local", "messages": [
                {"role": "user", "content": "x"}]})
        assert r.status_code == 200
        assert node["admit"] == 0 and node["ensure"] == 0        # no cold copy here
        got = t.got[0]
        assert got["body"]["model"] == "llm_title"
        assert got["routed"].endswith(";expect=warm;v=1")
        rec = node["routes"][-1]["fleet_route"]
        assert rec["trigger"] == "no_warm_local"
    finally:
        t.close()


def test_a_same_named_unit_with_other_attributes_is_not_the_named_unit(srv, node, monkeypatch):
    t = _Target([("200", {"ok": 1})])
    try:
        monkeypatch.setattr(srv, "FLEET_URL", "http://fleet.invalid:8801")
        impostor = _unit_node(t, "llm_title", {"class": "llm", "params_b": 8})
        monkeypatch.setattr(srv, "_fleet_view", lambda url: {
            "generated_at": time.time(), "hosts": {"far": {"nodes": [impostor]}}})
        with _client(srv) as c:
            r = c.post("/v1/chat/completions", json={"model": "llm_title", "messages": [
                {"role": "user", "content": "x"}]})
        assert r.status_code == 503 and node["admit"] == 1
        assert t.got == []
    finally:
        t.close()


def test_a_warm_local_unit_still_serves_without_looking_at_the_fleet(srv, node, monkeypatch):
    local = _Target([("200", {"ok": 1})])
    try:
        monkeypatch.setattr(type(srv.manager), "resident", property(lambda self: {"llm_title"}))
        monkeypatch.setattr(srv, "_vllm_up", lambda timeout=2.0, name="": True)
        monkeypatch.setattr(srv, "_base_of", lambda name: local.base)
        monkeypatch.setattr(srv, "FLEET_URL", "http://fleet.invalid:8801")
        monkeypatch.setattr(srv, "_fleet_view",
                            lambda url: (_ for _ in ()).throw(AssertionError("fleet consulted")))
        with _client(srv) as c:
            assert _chat(c).status_code == 200
    finally:
        local.close()


def test_a_stale_route_is_retried_and_the_record_shows_each_attempt(srv, node, monkeypatch):
    a, b = _Target([STALE]), _Target([("200", {"ok": 1})])
    try:
        # `a` is the quieter node, so it is ranked (and tried) first.
        view = {"generated_at": time.time(), "hosts": {
            "a": {"nodes": [{**a.node("na", True), "load": {"in_flight": 0}}]},
            "b": {"nodes": [{**b.node("na", True), "load": {"in_flight": 9}}]}}}
        monkeypatch.setattr(srv, "FLEET_URL", "http://fleet.invalid:8801")
        monkeypatch.setattr(srv, "_fleet_view", lambda url: view)
        with _client(srv) as c:
            r = _chat(c)
        assert r.status_code == 200
        attempts = node["routes"][-1]["fleet_route"]["attempts"]
        assert [x["result"] for x in attempts] == ["route_stale/not_resident", "ok"]
        assert len(a.got) == len(b.got) == 1
    finally:
        a.close(), b.close()


def test_when_both_attempts_fail_the_answer_names_both(srv, node, monkeypatch):
    a, b = _Target([STALE]), _Target([STALE])
    try:
        view = {"generated_at": time.time(), "hosts": {
            "a": {"nodes": [a.node("na", True)]}, "b": {"nodes": [b.node("na", True)]}}}
        monkeypatch.setattr(srv, "FLEET_URL", "http://fleet.invalid:8801")
        monkeypatch.setattr(srv, "_fleet_view", lambda url: view)
        with _client(srv) as c:
            r = _chat(c)
        assert r.status_code == 503
        d = r.json()["detail"]
        assert d["error"] == "route_failed" and len(d["attempts"]) == 2
    finally:
        a.close(), b.close()


def test_without_a_fleet_view_the_node_keeps_its_local_behaviour(srv, node, monkeypatch):
    monkeypatch.setattr(srv, "FLEET_URL", "http://fleet.invalid:8801")
    monkeypatch.setattr(srv, "_fleet_view", lambda url: None)      # beyond the stale bound
    with _client(srv) as c:
        r = _chat(c)
    assert r.status_code == 503 and node["admit"] == 1              # the local broker path
    assert node["demand"][-1]["fleet_route"]["decision"] == "no fleet view"   # served here, our record


# ── region policy at the facade ───────────────────────────────────────────

def test_a_request_may_not_widen_its_principals_region_allowance(srv, node, monkeypatch):
    monkeypatch.setattr(srv, "_request_principal",
                        lambda request: Principal(name="hub", owner="hub", regions=frozenset({"na"})))
    with _client(srv) as c:
        r = _chat(c, harmony_regions=["cn"])
    assert r.status_code == 403
    assert "cn" in r.text and "na" in r.text and "hub" in r.text


def test_the_allowance_confines_the_ranking_and_the_record_says_where_it_came_from(srv, node, monkeypatch):
    na, cn = _Target([("200", {"ok": 1})]), _Target([("200", {"ok": 1})])
    try:
        view = {"generated_at": time.time(), "hosts": {
            "n": {"nodes": [na.node("na", True)]}, "c": {"nodes": [cn.node("cn", True)]}}}
        monkeypatch.setattr(srv, "FLEET_URL", "http://fleet.invalid:8801")
        monkeypatch.setattr(srv, "_fleet_view", lambda url: view)
        monkeypatch.setattr(srv, "_request_principal",
                            lambda request: Principal(name="hub", owner="hub", regions=frozenset({"cn"})))
        with _client(srv) as c:
            r = _chat(c)
        assert r.status_code == 200 and len(cn.got) == 1 and na.got == []
        rec = node["routes"][-1]["fleet_route"]
        assert rec["regions"] == ["cn"] and rec["regions_source"] == "principal"
    finally:
        na.close(), cn.close()


def test_no_target_in_the_allowed_regions_is_a_refusal_not_an_out_of_policy_serve(srv, node, monkeypatch):
    na = _Target([])
    try:
        view = {"generated_at": time.time(), "hosts": {"n": {"nodes": [na.node("na", True)]}}}
        monkeypatch.setattr(srv, "FLEET_URL", "http://fleet.invalid:8801")
        monkeypatch.setattr(srv, "_fleet_view", lambda url: view)
        with _client(srv) as c:
            r = _chat(c, harmony_regions=["cn"])
        assert r.status_code == 503 and "cn" in r.text
        assert node["admit"] == 0 and na.got == []
    finally:
        na.close()


# ── the peer shortcut ─────────────────────────────────────────────────────

def test_the_request_path_never_probes_a_remote_peer(srv, node, monkeypatch):
    probes = []
    monkeypatch.setattr(srv, "_same_kind_peers", lambda: [("far", "http://203.0.113.9:8188")])
    monkeypatch.setattr(srv.httpx, "get", lambda url, **k: probes.append(url) or (_ for _ in ()).throw(OSError()))
    with _client(srv) as c:
        r = _chat(c)
    assert r.status_code == 503
    assert [p for p in probes if "203.0.113.9" in p] == []        # zero /health probes to a remote holder


def test_a_same_host_peer_holding_it_resident_is_forwarded_to_as_asked(srv, node, monkeypatch):
    peer = _Target([("200", {"ok": 1})])
    try:
        monkeypatch.setattr(srv, "_same_kind_peers", lambda: [("gpu1", peer.base)])
        monkeypatch.setattr(srv.httpx, "get", lambda url, **k: type("R", (), {
            "json": lambda self: {"units": {"llm_title": {"resident": True, "loading": False}}}})())
        with _client(srv) as c:
            r = _chat(c)
        assert r.status_code == 200
        assert peer.got[0]["body"]["model"] == "require:class=llm,params_b>=20"   # not rewritten
        assert node["demand"] == []            # the peer's record, not ours
        assert node["admit"] == 0
    finally:
        peer.close()


def test_a_same_host_peer_that_is_only_loading_is_not_a_shortcut(srv, monkeypatch):
    monkeypatch.setattr(srv, "_same_kind_peers", lambda: [("gpu1", "http://127.0.0.1:1")])
    monkeypatch.setattr(srv.httpx, "get", lambda url, **k: type("R", (), {
        "json": lambda self: {"units": {"llm_title": {"resident": False, "loading": True}}}})())
    assert srv._held_on_host("llm_title") is None
    assert srv._held_elsewhere("llm_title") == "http://127.0.0.1:1"   # warm-on-start still counts it


# ── the dry run ───────────────────────────────────────────────────────────

def test_the_dry_run_shows_vantage_regions_and_expectation(srv, node, monkeypatch):
    t = _Target([])
    try:
        monkeypatch.setattr(srv, "FLEET_URL", "http://fleet.invalid:8801")
        monkeypatch.setattr(srv, "_fleet_view", lambda url: _fleet_with(t))
        with _client(srv) as c:
            r = c.post("/harmony/route", json={"model": "require:class=llm",
                                               "messages": [{"role": "user", "content": "x"}]})
        fleet = r.json()["fleet"]
        assert fleet["trigger"] == "no_warm_local" and fleet["expect"] == "warm"
        assert fleet["chosen"] == t.base and "vantage" in fleet and fleet["regions"] == []
        assert t.got == []                                         # a dry run sends nothing
    finally:
        t.close()


def test_health_reports_the_revision_even_when_the_script_is_a_symlink(srv, tmp_path, monkeypatch):
    # Deployed nodes run `~/harmony-llm/server.py`, a symlink into a livestack
    # worktree; the revision must come from the real checkout, not the link's dir.
    monkeypatch.delenv("HARMONY_LLM_REV", raising=False)
    rev = srv._git_revision()
    assert len(rev) == 40 or rev == "unknown"
    from fastapi.testclient import TestClient
    h = TestClient(srv.app).get("/health").json()
    assert h["revision"] == srv._REVISION and h["contract"] == 1 and "region" in h


# ── a need only a node missing from the live view meets ───────────────────

def test_a_need_met_only_by_a_restarting_node_waits_for_it(srv, node, monkeypatch):
    """zz-whitby 2026-12-02: family!=inkling got "nothing satisfies" twice while
    flash_next's node restarted and dropped out of the fleet view. A node the view
    showed minutes ago still DECLARES its units: wait for it, re-reading the view."""
    t = _Target([("200", {"ok": 1})])
    try:
        url = "http://fleet.invalid:8801"
        monkeypatch.setattr(srv, "FLEET_URL", url)
        monkeypatch.setattr(srv, "FLEET_REMEMBERED_POLL_S", 0.05)
        flash = _unit_node(t, "flash_next", {"class": "llm", "family": "qwen", "params_b": 125})
        full = {"generated_at": time.time(), "hosts": {"far": {"nodes": [flash]}}}
        fleet_route._seen.pop(url, None)
        fleet_route._note_seen(url, full, time.time())           # seen before its restart
        calls = {"n": 0}

        def view(u):
            calls["n"] += 1
            return full if calls["n"] > 3 else {"generated_at": time.time(), "hosts": {}}

        monkeypatch.setattr(srv, "_fleet_view", view)
        with _client(srv) as c:
            r = _chat(c, model="require:class=llm,family=qwen")
        assert r.status_code == 200, r.text
        assert t.got and calls["n"] > 3
        assert node["routes"][-1]["fleet_route"]["waited_for_remembered_s"] >= 0
    finally:
        fleet_route._seen.pop("http://fleet.invalid:8801", None)
        t.close()


def test_a_need_nothing_ever_declared_meets_is_refused_at_once(srv, node, monkeypatch):
    """...and a need no node ever showed is refused at once, as before (histo's
    live test: require:class=llm,params_b=[100000,] within 30 s)."""
    t = _Target([("200", {"ok": 1})])
    try:
        url = "http://fleet.invalid:8801"
        monkeypatch.setattr(srv, "FLEET_URL", url)
        flash = _unit_node(t, "flash_next", {"class": "llm", "family": "qwen", "params_b": 125})
        full = {"generated_at": time.time(), "hosts": {"far": {"nodes": [flash]}}}
        fleet_route._seen.pop(url, None)
        fleet_route._note_seen(url, full, time.time())
        monkeypatch.setattr(srv, "_fleet_view", lambda u: full)
        started = time.time()
        with _client(srv) as c:
            r = _chat(c, model="require:class=llm,params_b=[100000,]", harmony_max_wait_s=300)
        assert r.status_code == 503 and time.time() - started < 5
        assert t.got == []
    finally:
        fleet_route._seen.pop("http://fleet.invalid:8801", None)
        t.close()


def test_a_need_met_only_by_a_node_gone_past_the_memory_is_an_outage_not_unsatisfied(srv, node, monkeypatch):
    """xc-tower-ubuntu 2026-12-03: tailscaled stopped for 20 minutes, flash_next fell out of
    the 900 s memory, and a valid requirement got "nothing satisfies". It now names the unit,
    its host and since when, so the caller can tell an outage from a bad requirement."""
    t = _Target([("200", {"ok": 1})])
    url = "http://fleet.invalid:8801"
    try:
        monkeypatch.setattr(srv, "FLEET_URL", url)
        flash = _unit_node(t, "flash_next", {"class": "llm", "family": "qwen", "params_b": 125})
        fleet_route._seen.pop(url, None)
        fleet_route._note_seen(url, {"generated_at": 0, "hosts": {"xc-tower-ubuntu": {"nodes": [flash]}}},
                               time.time() - 1200)
        monkeypatch.setattr(srv, "_fleet_view", lambda u: {"generated_at": time.time(), "hosts": {}})
        started = time.time()
        with _client(srv) as c:
            r = _chat(c, model="require:class=llm,family=qwen", harmony_max_wait_s=300)
        assert r.status_code == 503 and time.time() - started < 5, r.text
        detail = r.json()["detail"]
        assert detail.startswith("unreachable:") and "flash_next" in detail and "xc-tower-ubuntu" in detail
        assert "nothing satisfies" not in detail and r.headers.get("retry-after") == "30"
        assert srv._outcome_for(503, detail) == "unreachable"
        assert t.got == []
    finally:
        fleet_route._seen.pop(url, None)
        t.close()


def test_with_recent_adds_only_missing_nodes_seen_within_the_window():
    url = "http://fleet.test:1"
    a = _node("a", "na", True)
    b = _node("b", "na", True)
    fleet_route._seen.pop(url, None)
    fleet_route._note_seen(url, _view(a, b), 1000.0)
    live = _view(a)
    out = fleet_route.with_recent(live, url, max_age_s=900, now=1500.0)
    peers = [n["peer"] for h in out["hosts"].values() for n in h["nodes"]]
    assert sorted(peers) == sorted([a["peer"], b["peer"]])
    added = next(n for h in out["hosts"].values() for n in h["nodes"] if n["peer"] == b["peer"])
    assert added["ready"] is False and added["remembered"] and not added["units"][0]["resident"]
    stale = fleet_route.with_recent(live, url, max_age_s=900, now=2000.0)
    assert [n["peer"] for h in stale["hosts"].values() for n in h["nodes"]] == [a["peer"]]
    fleet_route._seen.pop(url, None)


def test_a_restarting_node_still_in_the_view_keeps_its_remembered_units():
    """zz-whitby 2026-12-02, 06:16: xc-tower-ubuntu restarting stayed in the view
    with no units; the row overwrote the memory and the node counted as present,
    so flash_next was forgotten and the critic got 'nothing satisfies' 12 times."""
    url = "http://fleet.test:2"
    t = _Target([])
    try:
        n = _unit_node(t, "flash_next", {"class": "llm", "family": "qwen"}, resident=True)
        fleet_route._seen.pop(url, None)
        fleet_route._note_seen(url, {"hosts": {"far": {"nodes": [n]}}}, 1000.0)
        restarting = {**n, "ready": False, "units": []}
        fleet_route._note_seen(url, {"hosts": {"far": {"nodes": [restarting]}}}, 1010.0)
        out = fleet_route.with_recent({"hosts": {"far": {"nodes": [restarting]}}}, url, now=1020.0)
        units = [u for h in out["hosts"].values() for x in h["nodes"] for u in x["units"]]
        assert [(u["kind"], u["resident"]) for u in units] == [("flash_next", False)]
        none = fleet_route.with_recent(None, url, now=1020.0)          # no view at all
        assert [u["kind"] for h in none["hosts"].values() for x in h["nodes"] for u in x["units"]] == ["flash_next"]
    finally:
        fleet_route._seen.pop(url, None)
        t.close()


def test_a_need_met_by_a_unit_its_node_stopped_listing_waits_for_it(srv, node, monkeypatch):
    t = _Target([("200", {"ok": 1})])
    try:
        url = "http://fleet.invalid:8801"
        monkeypatch.setattr(srv, "FLEET_URL", url)
        monkeypatch.setattr(srv, "FLEET_REMEMBERED_POLL_S", 0.05)
        flash = _unit_node(t, "flash_next", {"class": "llm", "family": "qwen", "params_b": 125})
        full = {"generated_at": time.time(), "hosts": {"far": {"nodes": [flash]}}}
        restarting = {"generated_at": time.time(),
                      "hosts": {"far": {"nodes": [{**flash, "ready": False, "units": []}]}}}
        fleet_route._seen.pop(url, None)
        fleet_route._note_seen(url, full, time.time())
        calls = {"n": 0}

        def view(u):
            calls["n"] += 1
            if calls["n"] == 1:
                return restarting
            return None if calls["n"] <= 3 else full                 # then no view, then back

        monkeypatch.setattr(srv, "_fleet_view", view)
        with _client(srv) as c:
            r = _chat(c, model="require:class=llm,family=qwen")
        assert r.status_code == 200, r.text
        assert t.got and calls["n"] > 3
    finally:
        fleet_route._seen.pop("http://fleet.invalid:8801", None)
        t.close()


def test_a_target_refusing_connections_while_it_restarts_is_retried_within_the_budget(srv, node, monkeypatch):
    """zz-whitby 2026-12-02 06:44: the view still called flash_next's node warm while
    it restarted; the forward was refused, nothing else met family!=inkling, and the
    caller got route_failed 502 in 3.5 s. Route again from a fresh view instead."""
    import socket
    t = _Target([("200", {"ok": 1})])
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead_port = s.getsockname()[1]              # nothing listens here
    try:
        url = "http://fleet.invalid:8801"
        monkeypatch.setattr(srv, "FLEET_URL", url)
        monkeypatch.setattr(srv, "FLEET_REMEMBERED_POLL_S", 0.05)
        dead = _node("127.0.0.1", "na", True, dead_port)
        dead["units"] = [{"kind": "flash_next", "resident": True,
                          "attributes": {"class": "llm", "family": "qwen"}}]
        back = _unit_node(t, "flash_next", {"class": "llm", "family": "qwen"}, resident=False)
        calls = {"n": 0}

        def view(u):
            calls["n"] += 1
            nodes = [dead] if calls["n"] <= 2 else [back]
            return {"generated_at": time.time(), "hosts": {"far": {"nodes": nodes}}}

        monkeypatch.setattr(srv, "_fleet_view", view)
        with _client(srv) as c:
            r = _chat(c, model="require:class=llm,family=qwen", harmony_max_wait_s=30)
        assert r.status_code == 200, r.text
        assert t.got and t.got[0]["routed"].endswith(";expect=cold;v=1")
    finally:
        fleet_route._seen.pop("http://fleet.invalid:8801", None)
        t.close()


def test_a_need_this_node_meets_still_fails_over_at_once(srv, node, monkeypatch):
    """The in-budget re-route is only for a need nowhere else can meet: a need a
    local unit meets keeps today's single retry and answer."""
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead_port = s.getsockname()[1]
    url = "http://fleet.invalid:8801"
    monkeypatch.setattr(srv, "FLEET_URL", url)
    dead = _node("127.0.0.1", "na", True, dead_port)
    monkeypatch.setattr(srv, "_fleet_view", lambda u: {"generated_at": time.time(),
                                                       "hosts": {"far": {"nodes": [dead]}}})
    started = time.time()
    with _client(srv) as c:
        r = _chat(c, harmony_max_wait_s=30)              # params_b>=20: a local unit meets it
    assert time.time() - started < 10
    assert r.status_code in (502, 503)
