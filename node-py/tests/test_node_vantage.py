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
