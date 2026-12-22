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



def test_a_card_claimed_by_two_hosts_is_filed_under_the_machine_its_id_names():
    # The FLUX node's second card is also the card of a TTS node that names its
    # host after its service: the split must still see one machine.
    lines = []
    flux = SpanPeer("t", ["t/a", "t/b"],
                    Unit("flux", {"vram_bytes": 36}, priority=30, reload_cost=120, max_devices=2))
    flux.candidate_memory = lambda: {d: {"capacity": {"vram_bytes": 24}} for d in ("t/a", "t/b")}
    tts = Unit("tts", {"vram_bytes": 4}, priority=20)
    for order in ((flux, OnePeer("t-tts", "t/b", tts)), (OnePeer("t-tts", "t/b", tts), flux)):
        broker = HostBroker(None, list(order), clock=lambda: 1000.0, log=lines.append,
                            default_capacity={"vram_bytes": 24})
        w = broker.snapshot([])
        assert {d.id: d.host_id for d in w.devices} == {"t/a": "t", "t/b": "t"}
        broker.admit(Request("r1", "flux", created_at=1000))
        assert sorted([c for c in flux.calls if c[0] == "warm"][-1][2]) == ["t/a", "t/b"]
    assert any("claimed by two hosts" in l and "'t-tts'" in l for l in lines)


def test_a_card_claimed_by_two_hosts_is_reported_once():
    lines = []
    a = OnePeer("t", "t/a", Unit("asr", {"vram": 6}, priority=10))
    b = OnePeer("t-gpu1", "t/a", Unit("llm", {"vram": 6}, priority=10))
    broker = HostBroker(None, [a, b], clock=lambda: 1000.0, log=lines.append)
    broker.snapshot([])
    broker.snapshot([])
    [line] = [l for l in lines if "claimed by two hosts" in l]
    assert "t/a" in line and "'t-gpu1'" in line
    assert {d.id: d.host_id for d in broker.snapshot([]).devices} == {"t/a": "t"}


def test_a_card_filed_under_its_machine_stays_there_whatever_answers_after():
    lines = []
    unit = lambda k: Unit(k, {"vram_bytes": 4}, priority=20)
    peers = [OnePeer("t-ocr", "t/a", unit("ocr")), OnePeer("t", "t/a", unit("asr")),
             OnePeer("t-sam", "t/a", unit("sam")), OnePeer("t-glm", "t/a", unit("glm"))]
    broker = HostBroker(None, peers, clock=lambda: 1000.0, log=lines.append)
    assert {d.id: d.host_id for d in broker.snapshot([]).devices} == {"t/a": "t"}
    broker.snapshot([])
    assert len([l for l in lines if "claimed by two hosts" in l]) == 3   # one per stray host


def _ram_free_while_flux_loads(monkeypatch, adopt=False, report=None, avail=50e9):
    """The host's free RAM as planned while a two-card unit needing 36 GB of it loads."""
    from livestack_node import meters
    monkeypatch.setattr(meters, "host_mem", lambda *a, **k: {"available_bytes": avail})
    devs = [Device("t/a", "t", capacity={"vram": 24}), Device("t/b", "t", capacity={"vram": 24})]
    flux = SpanPeer("t", ["t/a", "t/b"],
                    Unit("flux", {"vram": 36, "ram_bytes": 36e9}, priority=30, reload_cost=120,
                         max_devices=2, min_residency_s=60))
    broker = HostBroker(devs, [flux], clock=lambda: 1000.0,
                        default_capacity={"host_ram_reserve_bytes": 1e9})
    broker.host_id = "t"
    if report is not None:
        flux.report = lambda: report
    if adopt:
        flux.loading_units = lambda: {"flux": ("t/a", "t/b")}
        broker.snapshot([])
    else:
        broker.admit(Request("r1", "flux", created_at=1000))
    w = broker.snapshot([])
    assert len([p for p in w.placements if p.kind == "flux" and p.loading]) == 2
    return w.hosts["t"]["ram_bytes"]


def test_a_split_load_claims_host_ram_once_not_once_per_card(monkeypatch):
    # xc-tower-ubuntu 2026-12-22: FLUX depth (36.9 GB of RAM) loading on two cards was charged
    # 73.8 GB, the host read 0 bytes free, and a 0.47 GB embedder was refused for want of RAM.
    assert _ram_free_while_flux_loads(monkeypatch) == 50e9 - 1e9 - 36e9


def test_an_adopted_split_load_claims_host_ram_once(monkeypatch):
    assert _ram_free_while_flux_loads(monkeypatch, adopt=True) == 50e9 - 1e9 - 36e9


def test_a_load_is_charged_only_the_host_ram_it_has_not_taken_yet(monkeypatch):
    # MemAvailable already shows what a load has taken. Charging the whole claim as well read 0
    # free for ~2.5 min of every FLUX load (xc-tower-ubuntu 2026-12-22 17:49-17:52).
    free = _ram_free_while_flux_loads(monkeypatch, adopt=True, avail=20e9, report={"loading_host_bytes": {"flux": 30e9}})
    assert free == 20e9 - 1e9 - (36e9 - 30e9)


def test_a_load_that_took_more_than_it_declared_gives_nothing_back(monkeypatch):
    free = _ram_free_while_flux_loads(monkeypatch, adopt=True, avail=10e9, report={"loading_host_bytes": {"flux": 40e9}})
    assert free == 10e9 - 1e9


def test_a_load_nobody_measures_is_charged_in_full(monkeypatch):
    assert _ram_free_while_flux_loads(monkeypatch, report={"loading_host_bytes": {"flux": None}}) == 50e9 - 1e9 - 36e9


def test_a_peer_reports_the_measured_host_ram_of_its_loading_units_only():
    from livestack_node.hostbroker import RestPeer
    peer = RestPeer.__new__(RestPeer)
    peer._s = lambda: {"units": [{"kind": "flux", "loading": True, "host_held_bytes": 7},
                                 {"kind": "up", "loading": True, "resident": True, "host_held_bytes": 5},
                                 {"kind": "llm", "resident": False, "host_held_bytes": 3},
                                 {"kind": "idle", "loading": False, "host_held_bytes": 0}]}
    assert peer.report()["loading_host_bytes"] == {"flux": 7, "llm": 3}
