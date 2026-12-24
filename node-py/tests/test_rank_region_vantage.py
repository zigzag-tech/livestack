"""Ranking from a declared origin.

A caller with no links row of its own names WHERE it is asking from, and the
answer is measured from THERE, not from wherever the fleet broker happens to
sit:

* `vantage=region:<r>` — the median of the measured link rows of the hosts
  in region `r` to each node. The response carries `vantage_used`, the
  receipt that the ranking was re-based and not silently answered from the
  broker's own vantage.
* `vantage=relay:<id>` — a relay the operator declared in LIVESTACK_RELAYS
  (a vantage point the fleet cannot measure itself). Its links land in the
  fleet view as `relays`, and a rank from it returns real bands, not
  `unknown`.
"""
import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from livestack_node.fleet_rank import rank  # noqa: E402
from livestack_node.hostd import build_app  # noqa: E402


def _node(peer, host, *, region=None, kinds=("llm",)):
    n = {"peer": peer, "state": "fresh", "ready": True, "kinds": list(kinds),
         "detail": "resident", "unseen_seconds": 0.0,
         "load": {"in_flight": 0}, "device_id": f"{host}/dev"}
    if region:
        n["region"] = region
    return n


# Two NA hosts measured the CN node at very different times; the broker's own
# probe says something else again. A `region:na` asker must see the NA median
# (200 ms -> band <600), not the broker's 5 ms, and not the outlier 40 ms.
VIEW = {
    "generated_at": 1000.0,
    "hosts": {
        "na-a": {"region": None, "links": {"node-d": 180.0},
                 "nodes": [_node("http://na-a:8100/livestack", "na-a",
                                 region="na")]},
        "na-b": {"region": None, "links": {"node-d": 220.0},
                 "nodes": [_node("http://na-b:8100/livestack", "na-b",
                                 region="na")]},
        "node-d": {"links": {},     # the broker's own row: 5 ms, ignored
                     "nodes": [_node("http://100.64.241.1:8100/livestack",
                                     "node-d", region="cn",
                                     kinds=("llm",))]},
    },
}
VIEW["hosts"]["node-d"]["nodes"][0]["probe_ms"] = 5.0


def test_region_vantage_uses_the_regions_own_measured_links():
    r = rank(VIEW, "llm", vantage="region:na", now=1000.0)
    assert r["vantage_used"] == "region:na"
    cn = next(t for t in r["targets"]
              if t["target_id"] == "http://100.64.241.1:8100")
    # median([180, 220]) == 200 -> band <600. The broker's own 5 ms (<50) and
    # the 40 ms outlier must neither answer.
    assert cn["distance_ms"] == 200.0
    assert cn["distance_band"] == "<600"


def test_region_vantage_with_no_measured_members_has_no_opinion():
    r = rank(VIEW, "llm", vantage="region:eu", now=1000.0)
    assert r["vantage_used"] == "region:eu"
    cn = r["targets"][0]
    assert cn["distance_band"] == "unknown", "no EU links row: no opinion, never a guess"


# -- G.2: relays ----------------------------------------------------------------

RELAYS = {"na-public-a": {"region": "na",
                           "links": {"node-d": 61.0, "na-a": 3.0}}}


def test_relay_vantage_returns_real_bands():
    view = {**VIEW, "relays": RELAYS}
    r = rank(view, "llm", vantage="relay:na-public-a", now=1000.0)
    assert r["vantage_used"] == "relay:na-public-a"
    cn = next(t for t in r["targets"]
              if t["target_id"] == "http://100.64.241.1:8100")
    assert cn["distance_ms"] == 61.0
    assert cn["distance_band"] == "<200", "non-unknown, from the relay's own row"


def test_fleet_view_carries_the_declared_relays(monkeypatch):
    from livestack_node.hostbroker import HostBroker, relays_from_env

    monkeypatch.setenv("LIVESTACK_RELAYS", '{"na-public-a": {"region": "na", '
                       '"links": {"node-d": 61.0}}}')
    assert relays_from_env()["na-public-a"]["links"] == {"node-d": 61.0}
    broker = HostBroker(devices=[], peers=[], clock=lambda: 1000.0)
    view = broker.fleet_view()
    assert view["relays"]["na-public-a"]["region"] == "na"
    assert view["relays"]["na-public-a"]["links"]["node-d"] == 61.0

    # Unset: the key stays absent, exactly like a fleet that never declared one.
    monkeypatch.delenv("LIVESTACK_RELAYS", raising=False)
    assert "relays" not in HostBroker(
        devices=[], peers=[], clock=lambda: 1000.0).fleet_view()


def test_a_relay_rank_end_to_end_over_http(monkeypatch):
    """The full surface: /fleet/rank?via=relay:… against a broker whose fleet
    view carries the declared relays."""
    monkeypatch.setenv("LIVESTACK_REPLAN_INTERVAL", "0")

    view = {**VIEW, "relays": RELAYS}

    class _Broker:
        peers = []
        fleet_principals = None

        def fleet_view(self):
            return view

        def emit_rank(self, result):
            self.last = result

        def membership_snapshot(self):
            return []

    client = TestClient(build_app(_Broker()), raise_server_exceptions=False)
    body = client.get("/fleet/rank", params={"kind": "llm",
                                             "via": "relay:na-public-a"}).json()
    assert body["vantage_used"] == "relay:na-public-a"
    cn = next(t for t in body["targets"]
              if t["target_id"] == "http://100.64.241.1:8100")
    assert cn["distance_band"] != "unknown"
    assert cn["distance_ms"] == 61.0


def test_host_vantage_falls_back_to_its_own_region_median_when_link_row_missing():
    from livestack_node.fleet_rank import distance_to
    view = {
        "hosts": {
            "cn-asker": {"links": {"some-other-host": 10.0},
                         "nodes": [_node("http://cn-asker:8100/livestack", "cn-asker", region="cn")]},
            "cn-b": {"links": {"node-eu": 100.0},
                     "nodes": [_node("http://cn-b:8100/livestack", "cn-b", region="cn")]},
            "cn-c": {"links": {"node-eu": 120.0},
                     "nodes": [_node("http://cn-c:8100/livestack", "cn-c", region="cn")]},
            "node-eu": {"links": {},
                        "nodes": [_node("http://node-eu:8100/livestack", "node-eu", region="eu")]},
        },
    }
    far_row = view["hosts"]["node-eu"]["nodes"][0]
    # Missing direct cn-asker -> node-eu row: borrows cn median (100, 120) = 110, NOT eu or direct broker ping.
    assert distance_to(view, "node-eu", far_row, "host:cn-asker") == 110.0
    # Present direct link row wins over median.
    assert distance_to(view, "node-eu", far_row, "host:cn-b") == 100.0
    # Unknown host with no region label and no link row: still None, never a cross-region guess.
    assert distance_to(view, "node-eu", far_row, "host:ghost-host") is None


def test_host_vantage_never_filters_out_other_regions():
    from livestack_node.fleet_rank import distance_to
    # A cn host whose links table only measured cn peers must not make eu nodes ineligible in rank.
    view = {
        "generated_at": 1000.0,
        "hosts": {
            "cn-asker": {"links": {}, "nodes": [_node("http://cn-asker:8100/livestack", "cn-asker", region="cn")]},
            "eu-node": {"links": {}, "nodes": [_node("http://eu-node:8188/livestack", "eu-node", region="eu")]},
        },
    }
    assert distance_to(view, "eu-node", view["hosts"]["eu-node"]["nodes"][0], "host:cn-asker") is None
    r = rank(view, "llm", vantage="host:cn-asker", now=1000.0)
    assert any(t["target_id"] == "http://eu-node:8188" for t in r["targets"]), \
        f"cross-region node must stay eligible with host vantage: {r['targets']}"
