"""Classifications whose cold load would have to displace an existing tenant."""
import json
import time

import pytest

from livestack_node import placement, placement_default
from test_yakgrid_router import _Node, _Rows, fleet_route, router  # noqa: F401
from test_yakgrid_router_own_sends import OwnSends, _classifier_evidence, _row, _view

GIB = 1 << 30


def _candidates(near, far, all_cold=False):
    now = time.time()
    a = _row(near, at=now)
    a.update(ready=False, detail="no unit resident", device_id="h0/a",
             device_mem={"free": 23 * GIB, "capacity": 24 * GIB}, probe_ms=15)
    a["units"][0].update(resident=all_cold, footprint={"vram_bytes": 19 * GIB}, priority=110)
    metrics = a["inventory"]["units"]["u"]["llm"]
    metrics["decode_tok_s"]["model_revision"] = "measured:near"
    metrics["load_s"] = {**metrics["decode_tok_s"], "value": 8.0}
    b = _classifier_evidence(_row(far, at=now, in_flight=0 if all_cold else 2,
                                  wait_s=0 if all_cold else 11), now, 5)
    b.update(ready=not all_cold, device_id="h1/b", probe_ms=570,
             device_mem={"free": {"vram_bytes": 6 * GIB}, "capacity": 32 * GIB})
    b["units"][0].update(resident=not all_cold, footprint={"vram_bytes": 5 * GIB})
    view = _view(a, b)
    view["hosts"]["h0"]["nodes"].append({
        "state": "fresh", "device_id": "h0/a", "peer": "http://resident.invalid/livestack",
        "kinds": ["other"], "units": [
            {"kind": "other", "resident": True, "busy": all_cold, "priority": 115,
             "footprint": {"vram_bytes": 21 * GIB}}]})
    return view


@pytest.mark.parametrize("all_cold", [False, True])
def test_one_question_reaches_the_uncontested_worker_and_replays(router, monkeypatch, all_cold):  # noqa: F811
    from fastapi.testclient import TestClient

    near, far = _Node(), _Node()
    try:
        view = _candidates(near.base, far.base, all_cold)
        decisions, routes = _Rows(), _Rows()
        monkeypatch.setattr(router, "FLEET_URL", "http://fleet.invalid:8801")
        monkeypatch.setattr(fleet_route, "fleet_view", lambda *a, **k: view)
        monkeypatch.setattr(placement, "_LOG", decisions)
        monkeypatch.setattr(router, "ROUTES", routes)
        monkeypatch.setattr(router, "_PRINCIPALS", None)
        monkeypatch.setattr(router, "OWN", OwnSends())
        body = {"model": "require:class=llm", "state": {"message": "A task."},
                "questions": {"action": {"type": "choice", "criteria": {"a": "Inspect", "b": "Test"}}},
                "yakgrid_max_wait_s": 30, "yakgrid_urgency": "interactive"}
        with TestClient(router.app) as client:
            result = client.post("/v1/classifier", json=body)
        assert result.status_code == 200, result.text
        assert (len(near.got), len(far.got)) == (0, 1)
        record, = [v for v in decisions.rows if v.get("event") == "decision"]
        problem = json.loads(json.dumps(record["problem"]))
        assert record["chosen"] == far.base
        assert not record["fallback"]
        receipt = routes.rows[-1]["fleet_route"]
        assert receipt["placement"]["problem_id"] == problem["problem_id"]
        assert receipt["max_wait_s"] == 30 and receipt["expected_tokens"] == 1
        assert len(receipt["attempts"]) == 1
        assert receipt["expect"] == ("cold" if all_cold else "warm")
        assert "competing resident" in json.dumps(record)
        replay = placement_default.default_v1(problem)
        assert [r["id"] for r in replay["ranking"]] == [r["id"] for r in record["ranking"]]
        assert replay["ranking"][0]["id"] == far.base
    finally:
        near.close()
        far.close()


# A real server cannot expose exact simultaneous inventory contradictions or
# out-of-range numbers in its JSON. Test those boundaries at the ledger seam.
def _decision(view, tokens=1, single=True):
    problem, result = placement_default.problem_from_fleet(
        view, "llm", vantage="direct", require={"class": "llm"}, prefer=[],
        regions=[], expected_tokens=tokens, single_classifier=single, max_wait_s=30)
    ranking = placement_default.default_v1(problem)["ranking"]
    assert (ranking[0]["id"] if ranking else None) == result["chosen"]
    return result


@pytest.mark.parametrize("case", ["chat", "two", "other_card", "not_resident", "unmeasured",
                                  "stale", "own_unit", "smaller", "equal", "unknown_option",
                                  "different_host", "boolean", "malformed"])
def test_clear_or_inconclusive_evidence_keeps_the_existing_price(case):
    view = _candidates("http://a", "http://b")
    candidate, tenant = view["hosts"]["h0"]["nodes"]
    if case == "other_card":
        tenant["device_id"] = "h0/b"
    if case == "not_resident":
        tenant["units"][0]["resident"] = False
    if case == "unmeasured":
        del candidate["device_mem"]["capacity"]
    if case == "stale":
        tenant["state"] = "mia"
    if case == "own_unit":
        tenant["units"][0]["kind"] = "u"
    if case == "different_host":
        view["hosts"]["h1"]["nodes"].append(view["hosts"]["h0"]["nodes"].pop())
    if case in ("smaller", "unknown_option"):
        candidate["units"].append({"kind": "tiny", "resident": False, "attributes": {"class": "llm"},
                                   "footprint": {"vram_bytes": 2 * GIB} if case == "smaller" else {}})
    if case == "equal":
        tenant["units"][0]["footprint"]["vram_bytes"] = 5 * GIB
    if case == "boolean":
        candidate["device_mem"]["capacity"] = True
    if case == "malformed":
        candidate["device_mem"]["capacity"] = "24"
    got = _decision(view, tokens=2 if case == "two" else 1, single=case != "chat")
    assert got["chosen"] == "http://a"
    assert "competing resident" not in got["targets"][0]["reason"]


def test_sole_conflict_cannot_disable_admission_or_lift_a_hard_filter():
    view = _candidates("http://a", "http://b")
    view["hosts"]["h1"]["nodes"][0]["device_busy"] = "held"
    result = _decision(view)
    assert [v["target_id"] for v in result["targets"]] == ["http://a"]
    assert "competing resident" in result["targets"][0]["reason"]
    view["hosts"]["h0"]["nodes"][0]["device_busy"] = "also held"
    assert not _decision(view)["targets"]
