"""A caller's floor on decode speed, and prices that use the speed a unit has NOW.

zz-leaky, 2026-12-28: a 35B MoE with its experts in host RAM advertised its solo rate
(17-22 tok/s) while live requests decoded at 2-10 tok/s. It won 5,644 of 23,841 rounds and
half of what it won was refused or abandoned."""
import asyncio
import json
import os
import sys

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "examples", "yakgrid-llm"))

import fleet_route as fr  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from request_language import requirement_from  # noqa: E402
from selection import unit_inventory  # noqa: E402
from service_history import ServiceHistory  # noqa: E402

from livestack_node.demand_log import SpeedStats, UsageTail  # noqa: E402
from livestack_node.fleet_rank import finish_estimate, rank  # noqa: E402
from livestack_node.requirements import attrs_meet, declared_only  # noqa: E402

NOW = 1_800_000_000.0


def _obs(value, age=0.0, n=20, ttl=86400.0, **kw):
    return {"value": value, "sample_count": n, "measured_at": NOW - age, "ttl_s": ttl,
            "model_revision": "m", **kw}


def _node(name, solo=None, recent=None, age=0.0, resident=True, ms=30.0, load=8.0, used=0, cap=3, wait=0.0):
    llm = {"load_s": _obs(load)}
    if solo is not None:
        llm["decode_tok_s"] = _obs(solo, age, cohort="solo")
    if recent is not None:
        llm["decode_recent_tok_s"] = _obs(recent, age, ttl=600.0)
    return {"peer": f"http://{name}/livestack", "state": "fresh", "kinds": ["llm"], "ready": resident,
            "probe_ms": ms, "device_id": name, "load": {"in_flight": used, "pressure": 0.1},
            "units": [{"kind": "q", "resident": resident, "priority": 110,
                       "attributes": {"class": "llm", "aa_index": 25}}],
            "inventory": {"units": {"q": {"llm": llm, "queue": {
                "in_flight": used, "max_concurrent": cap, "waiting": 0, "estimated_wait_s": wait}}}}}


def _rank(*nodes, require=None, **kw):
    view = {"generated_at": NOW, "hosts": {n["device_id"]: {"nodes": [n]} for n in nodes}}
    return rank(view, "llm", now=NOW, require=require or {"class": "llm"}, **{"expected_tokens": 100, **kw})


def _why(result, name):
    return next(c.reason for c in result["candidates"] if c.host_id == name)


# --- the request language -------------------------------------------------------------

def test_the_floor_is_an_ordinary_clause_in_both_spellings():
    assert requirement_from({"model": "require:class=llm,decode_tok_s>=20"}) == {
        "class": "llm", "decode_tok_s>=": 20}
    assert requirement_from({"yakgrid_requires": {"class": "llm", "decode_tok_s": "[20,]"}}) == {
        "class": "llm", "decode_tok_s>=": 20}


@pytest.mark.parametrize("clause", [
    {"decode_tok_s": 20}, {"decode_tok_s<=": 20}, {"decode_tok_s>=": "fast"},
    {"decode_tok_s>=": True}, {"decode_tok_s>=": -1}, {"decode_tok_s>=": float("inf")}])
def test_a_floor_that_is_not_a_floor_is_refused(clause):
    with pytest.raises(HTTPException) as e:
        requirement_from({"yakgrid_requires": {"class": "llm", **clause}})
    assert e.value.status_code == 400


def test_the_planner_never_sees_a_measured_clause_as_a_missing_attribute():
    need = {"class": "llm", "decode_tok_s>=": 20}
    assert attrs_meet({"class": "llm"}, need)
    assert declared_only(need) == {"class": "llm"}


# --- the floor in the ranking ---------------------------------------------------------

FLOOR = {"class": "llm", "decode_tok_s>=": 20}


def test_a_unit_below_the_floor_is_rejected_even_when_it_is_the_only_one():
    r = _rank(_node("slow", solo=22, recent=4.1), require=FLOOR)
    assert r["chosen"] is None
    assert "decode_tok_s>=20" in _why(r, "slow") and "4.1" in _why(r, "slow")


def test_a_unit_at_the_floor_is_kept():
    assert _rank(_node("ok", recent=20), require=FLOOR)["chosen"] == "http://ok"


def test_a_unit_never_measured_is_not_rejected():
    assert _rank(_node("new"), require=FLOOR)["chosen"] == "http://new"


def test_an_old_measurement_does_not_reject_so_the_unit_can_be_measured_again():
    assert _rank(_node("slow", solo=5, recent=4, age=601), require=FLOOR)["chosen"] == "http://slow"


def test_a_node_that_publishes_only_its_solo_rate_is_held_to_it():
    assert _rank(_node("old", solo=12), require=FLOOR)["chosen"] is None


def test_the_floor_applies_to_a_cold_unit_it_was_measured_on():
    r = _rank(_node("slow", recent=4, resident=False), _node("fast", recent=60, resident=False), require=FLOOR)
    assert r["chosen"] == "http://fast"


# --- prices use the speed of now ------------------------------------------------------

def test_the_price_uses_the_recent_rate_not_the_solo_one():
    inv = _node("x", solo=20, recent=2)["inventory"]["units"]["q"]
    assert finish_estimate(inv, 100, False, NOW)["finish_s"] == 50.0


def test_two_recent_samples_do_not_set_a_price():
    inv = _node("x", solo=20)["inventory"]["units"]["q"]
    inv["llm"]["decode_recent_tok_s"] = _obs(2, n=2, ttl=600.0)
    assert finish_estimate(inv, 100, False, NOW)["finish_s"] == 5.0


def test_a_unit_that_collapsed_under_load_loses_to_a_cold_fast_one():
    r = _rank(_node("leaky", solo=22, recent=3), _node("whitby", solo=60, resident=False))
    assert r["chosen"] == "http://whitby"


def test_speed_stats_publish_the_last_ten_minutes_whatever_the_batch():
    s = SpeedStats()
    for i in range(20):
        s.observe("u", 22.0, None, in_flight=1, ts=NOW - 3600)
    for i in range(4):
        s.observe("u", 3.0, None, in_flight=4, ts=NOW - 60)
    got = s.summary("u", now=NOW)
    assert (got["decode_tok_s"], got["cohort"]) == (22.0, "solo")
    assert (got["decode_recent_tok_s"], got["decode_recent_tok_s_samples"]) == (3.0, 4)
    assert got["decode_recent_measured_at"] == NOW - 60
    row = unit_inventory({}, got)["llm"]["decode_recent_tok_s"]
    assert (row["value"], row["sample_count"], row["measured_at"], row["ttl_s"]) == (3.0, 4, NOW - 60, 600.0)
    assert "decode_recent_tok_s" not in s.summary("u", now=NOW + 700)


def test_the_router_reads_a_classifier_duration_uncapped():
    h = ServiceHistory(clock=lambda: 10.0)
    for _ in range(12):
        h._append(("u", 1, "routed"), 10.0, 20.0)
    seen = h.classifier_observation("u", "m", wall=NOW)
    assert seen["value"] == 20.0
    inv = _node("x", solo=20)["inventory"]["units"]["q"]
    inv["llm"]["classifier_service_s"] = seen
    assert finish_estimate(inv, 1, False, NOW, single_classifier=True)["estimated_service_s"] == 20.0


def _timed(completion, **timings):
    tail = UsageTail()
    tail.feed(json.dumps({"usage": {"prompt_tokens": 900, "completion_tokens": completion},
                          "timings": timings}).encode())
    return tail.speed(sent_at=1.0)


def test_prompt_reading_counts_for_an_answer_that_was_not_streamed():
    got = _timed(45, prompt_ms=8300.5, predicted_per_second=16.9)
    assert (got["first_token_ms"], got["decode_tok_s"]) == (8300.5, 16.9)


# --- a refusal with a free slot elsewhere ---------------------------------------------

def _send(statuses, spare, max_attempts=2, clock=None):
    """Drive send_routed over fake targets; returns (status, targets asked, attempts, body)."""
    asked, attempts = [], []

    async def handler(req):
        asked.append(req.url.host)
        if clock:
            clock()
        status = statuses[req.url.host]
        if status is None:
            raise httpx.ConnectError("down")
        return httpx.Response(status, json={"from": req.url.host})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            resp, _ = await fr.send_routed(
                first=("http://a", "warm"), rechoose=lambda tried: (None, "cold"),
                spare=spare, router_id="r", request_id="i", method="POST", path="chat/completions",
                body=b"{}", headers={}, params={}, timeout=5, attempts=attempts, client=c,
                max_attempts=max_attempts)
            return resp.status_code, json.loads(await resp.aread())
    status, body = asyncio.run(go())
    return status, asked, attempts, body


def test_a_full_queue_is_retried_once_on_a_loaded_host_with_a_free_slot():
    status, asked, attempts, _ = _send({"a": 429, "b": 200}, lambda tried: "http://b")
    assert (status, asked) == (200, ["a", "b"])
    assert [a["result"] for a in attempts] == ["429", "ok"]


def test_a_full_queue_with_nowhere_free_stays_a_429():
    status, asked, _, body = _send({"a": 429}, lambda tried: None)
    assert (status, asked, body) == (429, ["a"], {"from": "a"})


def test_the_retry_happens_once():
    status, asked, _, _ = _send({"a": 429, "b": 429}, lambda tried: "http://b", max_attempts=5)
    assert (status, asked) == (429, ["a", "b"])


def test_a_retry_that_cannot_connect_returns_the_first_refusal():
    status, asked, _, body = _send({"a": 429, "b": None}, lambda tried: "http://b")
    assert (status, asked, body) == (429, ["a", "b"], {"from": "a"})


def test_a_refusal_after_waiting_is_final(monkeypatch):
    t = [0.0]
    monkeypatch.setattr(fr.time, "monotonic", lambda: t[0])
    status, asked, _, _ = _send({"a": 429, "b": 200}, lambda tried: "http://b",
                                clock=lambda: t.__setitem__(0, t[0] + 30))
    assert (status, asked) == (429, ["a"])


def test_the_spare_is_loaded_with_a_free_slot_and_not_yet_tried():
    rec = {"targets": [
        {"target_id": "a", "reason": "band<50", "slot_available": True},
        {"target_id": "b", "reason": "cold, and its load pays for itself", "slot_available": True},
        {"target_id": "c", "reason": "band<50", "slot_available": False},
        {"target_id": "d", "reason": "band<600", "slot_available": True}]}
    assert fr.spare_target(rec, ["a"]) == "d"
    assert fr.spare_target(rec, ["a", "d"]) is None


# --- two units of one model on one node (zz-leaky, 2026-12-28: `decode_tok_s>=1000` was served) ---

def _with_long_sibling(node, model="M", long_model="M"):
    unit = node["units"][0]
    unit["attributes"]["model"] = model
    node["units"].append({"kind": "q_long", "resident": False, "priority": 100,
                          "attributes": {**unit["attributes"], "model": long_model}})
    node["inventory"]["units"]["q_long"] = {"llm": {}, "queue": {"in_flight": 0, "max_concurrent": 2, "waiting": 0}}
    return node


def test_an_unmeasured_unit_is_held_to_its_siblings_speed_when_the_model_is_the_same():
    floor = {"class": "llm", "decode_tok_s>=": 20}
    r = _rank(_with_long_sibling(_node("a", solo=22, recent=4)), require=floor)
    assert r["chosen"] is None and "too slow" in _why(r, "a") and "4 tok/s" in _why(r, "a")
    # another model, or a sibling measured too long ago, says nothing about it
    assert _rank(_with_long_sibling(_node("a", solo=22, recent=4), long_model="N"), require=floor)["chosen"]
    assert _rank(_with_long_sibling(_node("a", solo=22, recent=4, age=700)), require=floor)["chosen"]


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    import importlib.util
    units = tmp_path_factory.mktemp("units") / "units.json"
    attrs = {"class": "llm", "params_b": 35}
    units.write_text(json.dumps([
        {"name": "q", "model": "m", "port": 8197, "footprint_gb": 1, "attributes": {**attrs, "model": "M"}},
        {"name": "q_long", "model": "m", "port": 8198, "footprint_gb": 1, "attributes": {**attrs, "model": "M"}},
        {"name": "other", "model": "n", "port": 8199, "footprint_gb": 1, "attributes": {**attrs, "model": "N"}}]))
    with pytest.MonkeyPatch.context() as env:
        env.setenv("YAKGRID_LLM_UNITS_FILE", str(units))
        path = os.path.join(os.path.dirname(__file__), "..", "examples", "yakgrid-llm", "server.py")
        spec = importlib.util.spec_from_file_location("yakgrid_llm_server_floor", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules["yakgrid_llm_server_floor"] = module
        spec.loader.exec_module(module)
        yield module


def _post(srv, monkeypatch, speeds, floor):
    """The planner's calls and the answer for a floor, where `speeds` is what each unit measured."""
    import time

    from fastapi.testclient import TestClient
    calls = []
    now = time.time()

    def summary(name, now=now):
        v = speeds.get(name)
        return {} if v is None else {"cohort": "solo", "measured_at": now, "decode_tok_s": v, "decode_tok_s_samples": 9}

    def admit(kind="", **kw):
        calls.append((kind, kw.get("requires")))
        return {"granted": False, "defer_reason": "stub"}

    monkeypatch.setattr(srv.SPEED, "summary", summary)
    monkeypatch.setattr(srv, "admit", admit)
    monkeypatch.setattr(srv, "MULTI_NODE", True)
    r = TestClient(srv.app).post("/v1/chat/completions", json={
        "model": f"require:class=llm,decode_tok_s>={floor}", "max_tokens": 5, "yakgrid_max_wait_s": 0,
        "messages": [{"role": "user", "content": "hi"}]})
    return calls, r


def test_a_node_whose_units_are_all_too_slow_refuses_without_asking_the_planner(srv, monkeypatch):
    calls, r = _post(srv, monkeypatch, {"q": 17.0, "other": 9.0}, 1000)
    assert r.status_code == 503 and "too slow" in r.text and "17 tok/s" in r.text
    assert calls == []


def test_the_planner_is_asked_for_a_unit_that_meets_the_floor_not_for_any_unit(srv, monkeypatch):
    calls, _ = _post(srv, monkeypatch, {"q": 17.0, "other": 90.0}, 50)
    assert calls and all(c == ("other", None) for c in calls)


def test_with_nothing_too_slow_the_planner_still_chooses(srv, monkeypatch):
    calls, _ = _post(srv, monkeypatch, {"q": 60.0, "other": 90.0}, 50)
    assert calls and all(c == ("", {"class": "llm"}) for c in calls)
