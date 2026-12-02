"""The reservation ledger across a host-broker restart: load times are kept on disk,
and a load its node reports running is adopted as in flight (reserved, protected)."""
from livestack_node.hostbroker import HostBroker
from livestack_node.planner import Device, Evict, Placement, Request, Unit
from livestack_node.reservations import ReservationLedger

from test_hostbroker import FakePeer

GB = 1e9
CARD = Device("gpu0", "h", {"vram_bytes": 24 * GB})


def test_load_times_survive_a_restart(tmp_path):
    path = str(tmp_path / "load-times-h.json")
    led = ReservationLedger(load_times_path=path, log=lambda *_: None)
    led.reserve("flux", "gpu0", {"vram_bytes": 20 * GB})
    led.arrived("flux", "gpu0", 549.0)
    assert ReservationLedger(load_times_path=path, log=lambda *_: None).load_s == {"flux": 549.0}


class LoadingNode(FakePeer):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.loading = {}

    def loading_units(self):
        return self.loading


def test_a_load_a_node_reports_running_is_adopted_after_a_restart():
    big = Unit("big", {"vram_bytes": 20 * GB}, priority=30)
    llm = Unit("llm", {"vram_bytes": 20 * GB}, priority=10)
    node = LoadingNode("h", "gpu0", big)
    node.loading = {"big": []}
    broker = HostBroker([CARD], [node, FakePeer("h", "gpu0", llm)], clock=lambda: 100.0)
    w = broker.snapshot([])
    rows = [p for p in w.placements if p.kind == "big"]
    assert rows and rows[0].loading and not rows[0].served
    # It holds the card: a more important request waits instead of loading beside it
    # (or evicting a load already minutes in).
    p = broker.plan_and_apply([Request("r", "llm", created_at=100.0, wait_budget_s=30.0)])
    assert not p.of(Evict) and not [c for c in node.calls if c[0] == "warm"]
