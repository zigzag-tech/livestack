"""A broker that has not heard from its nodes since a restart answers "not ready,
retry_after_s" (as the drain fence does), not a refusal a caller must guess is permanent.
zz-whitby 2026-12-02: an intent seconds after a restart was refused "unknown kind"."""
import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from livestack_node import hostd  # noqa: E402
from livestack_node.planner import Defer  # noqa: E402

from test_hostd_admit_wait import _Broker, _Plan  # noqa: E402


class Unknown(_Broker):
    def plan_and_apply(self, requests, _last):
        req = requests[0]
        why = f"no unit satisfies {dict(req.requires)}" if req.requires else "unknown kind"
        return _Plan([Defer(request_id=req.id, reason=why)])


def test_unknown_kind_within_the_startup_grace_is_not_ready(monkeypatch):
    monkeypatch.setenv("LIVESTACK_STARTUP_GRACE_S", "60")
    c = TestClient(hostd.build_app(Unknown(grant_after=0)))
    r = c.post("/admit", json={"kind": "inkling_mini"}).json()
    assert r["granted"] is False and r["not_ready"] and 0 < r["retry_after_s"] <= 5
    assert "starting" in r["reason"]


def test_after_the_grace_unknown_kind_is_a_refusal(monkeypatch):
    monkeypatch.setenv("LIVESTACK_STARTUP_GRACE_S", "0")
    c = TestClient(hostd.build_app(Unknown(grant_after=0)))
    r = c.post("/admit", json={"kind": "inkling_mini"}).json()
    assert r["granted"] is False and "retry_after_s" not in r
    assert r["defer_reason"] == "unknown kind"
