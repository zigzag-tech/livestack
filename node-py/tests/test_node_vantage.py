import sys
from pathlib import Path

HERE = Path(__file__).resolve().parents[1] / "examples" / "harmony-llm"
sys.path.insert(0, str(HERE))
import fleet_route  # noqa: E402


def test_node_vantage_prefers_host_id_and_falls_back_to_region(monkeypatch):
    for var in ("LIVESTACK_HOST_ID", "HARMONY_HOST_ID", "LIVESTACK_MACHINE_ID", "LIVESTACK_NODE_REGION"):
        monkeypatch.delenv(var, raising=False)
    assert fleet_route.node_vantage() == "direct"
    monkeypatch.setenv("LIVESTACK_NODE_REGION", "cn")
    assert fleet_route.node_vantage() == "region:cn"
    monkeypatch.setenv("LIVESTACK_HOST_ID", "zz-lh-relay")
    assert fleet_route.node_vantage() == "host:zz-lh-relay"


def test_choose_falls_back_when_host_absent_from_fleet_view(monkeypatch):
    for var in ("LIVESTACK_HOST_ID", "HARMONY_HOST_ID", "LIVESTACK_MACHINE_ID", "LIVESTACK_NODE_REGION"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LIVESTACK_HOST_ID", "pure-router-host")
    monkeypatch.setenv("LIVESTACK_NODE_REGION", "cn")
    view = {
        "generated_at": 1000.0,
        "hosts": {
            "cn-a": {"links": {"cn-b": 20.0}, "nodes": [{"peer": "http://cn-a:8188/livestack", "state": "fresh", "ready": True, "kinds": ["llm"], "load": {"in_flight": 0}, "device_id": "cn-a/d", "region": "cn", "units": []}]},
            "cn-b": {"links": {}, "nodes": [{"peer": "http://cn-b:8188/livestack", "state": "fresh", "ready": True, "kinds": ["llm"], "load": {"in_flight": 0}, "device_id": "cn-b/d", "region": "cn", "units": []}]},
        },
    }
    assert fleet_route.effective_vantage(view) == "region:cn"
    # Host present with links uses host vantage directly.
    view["hosts"]["pure-router-host"] = {"links": {"cn-b": 5.0}, "nodes": []}
    assert fleet_route.effective_vantage(view) == "host:pure-router-host"


def test_unmeasured_region_fallback_never_fabricates_zero_ms_distance():
    from livestack_node import fleet_rank
    view = {
        "hosts": {
            "cn-r": {"links": {}, "nodes": [{"peer": "http://cn-r:8188/livestack", "region": "cn"}]},
            "cn-n": {"links": {}, "nodes": [{"peer": "http://cn-n:8766/livestack", "region": "cn"}]},
        },
    }
    # Same-host really is 0 ms:
    assert fleet_rank.distance_to(view, "cn-r", {}, "host:cn-r") == 0.0
    # Unmeasured same-region pair for a HOST vantage is UNKNOWN, never a fictional 0 ms link:
    assert fleet_rank.distance_to(view, "cn-n", {}, "host:cn-r") is None
    # Region-local member for a REGION vantage is local to the region, cross-region unmeasured is not:
    assert fleet_rank.distance_to(view, "cn-n", {}, "region:cn") == 0.0
    view["hosts"]["na-n"] = {"links": {}, "nodes": [{"peer": "http://na-n:8766/livestack", "region": "na"}]}
    assert fleet_rank.distance_to(view, "na-n", {}, "region:cn") is None
    # Regional median estimate from an actual measured pair is still used as estimate:
    view["hosts"]["cn-r2"] = {
        "links": {"cn-n": 24.0},
        "nodes": [{"peer": "http://cn-r2:8188/livestack", "region": "cn"}],
    }
    assert fleet_rank.distance_to(view, "cn-n", {}, "host:cn-r") == 24.0
