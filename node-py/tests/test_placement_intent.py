"""Placement intents (fleet placement increment 4): a host's own planner decides, and
refuses with its reason; the fleet call tries the ranked hosts in order and acts only
when LIVESTACK_FLEET_PLACEMENT=on."""
import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from livestack_node import hostd  # noqa: E402
from livestack_node.planner import Defer, Grant, Load, Unit  # noqa: E402
from livestack_node.unit_catalog import UnitCatalog  # noqa: E402

from test_hostd_admit_wait import _Broker, _Plan  # noqa: E402

GB = 1e9


@pytest.fixture(autouse=True)
def placement_without_background_loop(monkeypatch):
    # The intent fixture owns no devices. Starting a real reconcile thread
    # for each HTTP client leaves it sweeping a partial broker after teardown.
    monkeypatch.setenv("LIVESTACK_REPLAN_INTERVAL", "0")


class Broker(_Broker):
    def __init__(self, answer):
        super().__init__(grant_after=0)
        self.answer = answer
        self.asked = []
        self.host_id, self.link_peers, self.link_ms = "a", [], {}
        self.catalog = UnitCatalog()
        self.catalog.observe([("llm", Unit("llm", {"vram_bytes": 10 * GB}, engine="vllm",
                                           attributes={"class": "llm"}), "a", "n")])
        self.capacity_advert = lambda: {"host": "a", "engines": ["vllm"], "hosts": {},
                                        "cards": [{"device": "a/0", "free": {"vram_bytes": 20 * GB}}]}

    def plan_and_apply(self, requests, _last):
        req = requests[0]
        self.asked.append(req)
        if self.answer == "grant":
            return _Plan([Load(kind=req.kind, device_id="a/0"),
                          Grant(request_id=req.id, kind=req.kind, device_id="a/0")])
        return _Plan([Defer(request_id=req.id, reason="residency floor: x loaded 3s ago")])


def uid(c):
    return c.get("/harmony/units").json()["units"][0]["unit_id"]


def test_an_intent_is_decided_by_the_hosts_own_planner():
    b = Broker("grant")
    c = TestClient(hostd.build_app(b))
    r = c.post(f"/harmony/units/{uid(c)}/place", json={"owner": "test"}).json()
    assert r["placed"] and r["loaded"] and r["devices"] == ["a/0"]
    assert b.asked[0].kind == "llm" and b.asked[0].owner == "placement:test"
    refused = TestClient(hostd.build_app(Broker("defer")))
    r = refused.post(f"/harmony/units/{uid(refused)}/place", json={}).json()
    assert not r["placed"] and r["refusal"].startswith("residency floor")
    assert not c.post("/harmony/units/nope/place", json={}).json()["placed"]


def test_fleet_placement_is_a_dry_run_unless_switched_on(monkeypatch):
    b = Broker("grant")
    c = TestClient(hostd.build_app(b))
    monkeypatch.setattr(hostd, "FLEET_PLACEMENT", "dry-run")
    r = c.post("/harmony/placement/place", json={"unit_id": uid(c)}).json()
    assert r["dry_run"] and not r["placed"] and b.asked == []
    monkeypatch.setattr(hostd, "FLEET_PLACEMENT", "on")
    r = c.post("/harmony/placement/place", json={"unit_id": uid(c)}).json()
    assert r["placed"] and r["host"] == "a" and len(b.asked) == 1


def test_a_refusal_moves_on_to_the_next_host(monkeypatch):
    b = Broker("defer")
    b.link_peers = ["b=http://b:8799"]
    b.capacity_advert = lambda: {"host": "a", "engines": ["vllm"], "hosts": {},
                                 "cards": [{"device": "a/0", "free": {"vram_bytes": 20 * GB}}]}
    monkeypatch.setattr(hostd, "FLEET_PLACEMENT", "on")
    remote_ad = {"host": "b", "engines": ["vllm"], "hosts": {},
                 "cards": [{"device": "b/0", "free": {"vram_bytes": 15 * GB}}]}

    # b serves the unit too (a host with room that serves no node for it is not a fit)
    remote = UnitCatalog()
    remote.observe([("llm", Unit("llm", {"vram_bytes": 10 * GB}, engine="vllm",
                                 attributes={"class": "llm"}), "b", "http://b:9000/livestack")])

    def get(url, timeout=5):
        return {"host": "b", "units": remote.view()} if "/units" in url else remote_ad
    monkeypatch.setattr(hostd, "_http_json", get)
    sent = []
    monkeypatch.setattr(hostd, "_post_json", lambda url, body, timeout=30.0:
                        sent.append(url) or {"placed": True, "host": "b"})
    c = TestClient(hostd.build_app(b))
    r = c.post("/harmony/placement/place", json={"unit_id": uid(c)}).json()
    assert r["placed"] and r["host"] == "b"
    assert [t["host"] for t in r["tried"]] == ["a", "b"] and sent[0].startswith("http://b:8799/")


def test_a_host_whose_weights_are_gone_is_asked_to_fetch_them_not_to_place(monkeypatch, tmp_path):
    """OpenSpec 3.3: b's node serves the unit but its advert says the weights are not there, so
    the fleet call asks b to fetch them from a (whose advert lists them) and places elsewhere."""
    weights_dir = tmp_path / "w"
    weights_dir.mkdir()
    b = Broker("defer")
    b.link_peers = ["b=http://b:8799"]
    unit = Unit("llm", {"vram_bytes": 10 * GB}, engine="vllm",
                attributes={"class": "llm", "weights_path": str(weights_dir)})
    b.catalog = UnitCatalog()
    b.catalog.observe([("llm", unit, "a", "n")])
    monkeypatch.setattr(hostd, "FLEET_PLACEMENT", "on")
    remote = UnitCatalog()
    remote.observe([("llm", unit, "b", "http://b:9000/livestack")])
    uid_ = remote.view()[0]["unit_id"]
    remote_ad = {"host": "b", "engines": ["vllm"], "hosts": {},
                 "cards": [{"device": "b/0", "free": {"vram_bytes": 30 * GB}}],
                 "weights": [{"unit_id": uid_, "weights": f"path:{weights_dir}", "present": False}]}

    def get(url, timeout=5):
        return {"host": "b", "units": remote.view()} if "/units" in url else remote_ad
    monkeypatch.setattr(hostd, "_http_json", get)
    sent = []
    monkeypatch.setattr(hostd, "_post_json", lambda url, body, timeout=30.0:
                        sent.append((url, body)) or {"started": True})
    c = TestClient(hostd.build_app(b))
    mine = c.get("/harmony/capacity").json()
    assert mine["weights"] == [{"unit_id": uid_, "names": ["llm"], "weights": f"path:{weights_dir}",
                                "present": True}]
    r = c.post("/harmony/placement/place", json={"unit_id": uid_}).json()
    fetch = [t for t in r["tried"] if t.get("fetching_from")]
    assert fetch and fetch[0]["host"] == "b" and fetch[0]["fetching_from"] == "a"
    assert sent == [(f"http://b:8799/harmony/units/{uid_}/fetch", {"from": "a"})]
