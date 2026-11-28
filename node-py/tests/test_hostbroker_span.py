"""The broker dispatches a split unit as one warm naming every card, and charges
each card its share while the load is in flight and once it is resident."""
from livestack_node.hostbroker import HostBroker
from livestack_node.planner import Device, Placement, Request, Unit


class SpanPeer:
    """A node that starts its worker on whichever of its cards the plan names."""
    def __init__(self, host, candidates, unit):
        self.host_id, self.device_id = host, candidates[0]
        self.device_candidates = tuple(candidates)
        self._unit, self.calls, self._span = unit, [], None

    def units(self):
        return {self._unit.kind: self._unit}

    def placements(self):
        if not self._span:
            return []
        devices, shares = self._span
        return [Placement(self._unit.kind, d, loaded_at=0, span=devices, share=shares[d])
                for d in devices]

    def warm(self, kind, device=None, budget=None, devices=None, budgets=None, shares=None):
        self.calls.append(("warm", kind, tuple(devices or ()), dict(budgets or {})))

    def arrive(self, shares):
        self._span = (tuple(shares), shares)

    def evict(self, kind):
        self.calls.append(("evict", kind)); self._span = None


class OnePeer:
    def __init__(self, host, device, unit):
        self.host_id, self.device_id, self._unit, self.calls = host, device, unit, []

    def units(self):
        return {self._unit.kind: self._unit}

    def placements(self):
        return []

    def warm(self, kind, device=None, budget=None):
        self.calls.append(("warm", kind, device))

    def evict(self, kind):
        self.calls.append(("evict", kind))


def world():
    devs = [Device("t/a", "t", capacity={"vram": 24}), Device("t/b", "t", capacity={"vram": 24})]
    flux = SpanPeer("t", ["t/a", "t/b"],
                    Unit("flux", {"vram": 36}, priority=30, reload_cost=120, max_devices=2,
                         min_residency_s=60))
    tts = OnePeer("t", "t/b", Unit("tts", {"vram": 19}, priority=20, reload_cost=30))
    return HostBroker(devs, [flux, tts], clock=lambda: 1000.0), flux, tts


def test_a_split_load_is_one_warm_naming_both_cards():
    broker, flux, _ = world()
    broker.admit(Request("r1", "flux", created_at=1000))
    [(_, kind, devices, budgets)] = [c for c in flux.calls if c[0] == "warm"]
    assert kind == "flux" and sorted(devices) == ["t/a", "t/b"] and set(budgets) == set(devices)


def test_a_split_load_in_flight_charges_each_card_its_share():
    broker, flux, tts = world()
    broker.admit(Request("r1", "flux", created_at=1000))
    w = broker.snapshot([Request("r2", "tts", created_at=1000)])
    loading = [p for p in w.placements if p.kind == "flux"]
    assert sorted(p.device_id for p in loading) == ["t/a", "t/b"]
    assert all(p.loading and p.span and p.share["vram"] <= 24 for p in loading)
    assert sum(p.share["vram"] for p in loading) == 36


def test_an_eviction_of_a_split_copy_frees_both_cards():
    broker, flux, tts = world()
    flux.arrive({"t/a": {"vram": 18}, "t/b": {"vram": 18}})
    broker.admit(Request("r1", "tts", created_at=1000))
    assert ("evict", "flux") in flux.calls
    assert ("warm", "tts", "t/b") in tts.calls or ("warm", "tts", "t/a") in tts.calls
