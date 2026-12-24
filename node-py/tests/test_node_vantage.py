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
