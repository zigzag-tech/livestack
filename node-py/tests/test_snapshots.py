"""`plan()` records can be re-run, not only read (spec unit-composition,
"A `plan()` decision can be replayed from its record").

scheduler-policy-routine design §10: "today's host ledger records lack unit
footprints and device capacities, so `plan()` cannot be replayed from them".
These drive the real HostBroker, so the record under test is the one
production writes."""
import os

from livestack_node.hostbroker import HostBroker
from livestack_node.ledger import JsonlLedger, validate
from livestack_node.planner import Device, Placement, Residency, Unit, WorldState, plan
from livestack_node.replay_plan import replay
from livestack_node.snapshots import SnapshotStore, snapshot_hash, world_from_json, world_to_json


class Peer:
    def __init__(self, unit, resident=False, device="h/gpu0"):
        self.host_id, self.device_id, self._unit, self._resident = "h", device, unit, resident
        self.calls = []

    def units(self):
        return {self._unit.kind: self._unit}

    def placements(self):
        return [Placement(self._unit.kind, self.device_id, loaded_at=0)] if self._resident else []

    def warm(self, kind, device=None, budget=None):
        self.calls.append(("warm", kind))
        self._resident = True

    def evict(self, kind):
        self.calls.append(("evict", kind))
        self._resident = False


def _world():
    return WorldState(
        devices=(Device("h/gpu0", "h", capacity={"vram_bytes": 24}),),
        units={"llm": Unit("llm", {"vram_bytes": 21}, priority=10, residency=Residency.SOFT_PIN,
                           attributes={"class": "llm"}, servable_on=frozenset({"h/gpu0"}),
                           footprint_source="vllm-startup"),
               "embed": Unit("embed", {"vram_bytes": 4}, priority=50)},
        placements=(Placement("embed", "h/gpu0"),), now=100.0,
        demand={"llm": 2.0}, measured_free={"h/gpu0": {"vram_bytes": 20}})


def test_world_round_trips_exactly():
    w = _world()
    payload = world_to_json(w)
    back, _ = world_from_json(payload)
    assert back == w
    assert snapshot_hash(world_to_json(back)) == snapshot_hash(payload)


def test_identical_states_share_one_file_and_the_cap_evicts_oldest(tmp_path):
    s = SnapshotStore(str(tmp_path), max_bytes=10**9)
    h1, h2 = s.put(_world()), s.put(_world())
    assert h1 == h2 and len(os.listdir(tmp_path)) == 1
    small = SnapshotStore(str(tmp_path / "small"), max_bytes=1)
    small.PRUNE_EVERY_S = 0           # prune on every write here: the cap is under test
    small.put(_world())
    other = WorldState(devices=_world().devices, units=_world().units, now=200.0)
    small.put(other)
    assert len(os.listdir(tmp_path / "small")) <= 1


def test_every_plan_row_points_at_a_snapshot_that_replays(tmp_path):
    led = JsonlLedger(str(tmp_path / "host.jsonl"))
    store = SnapshotStore(str(tmp_path / "snaps"))
    llm = Peer(Unit("llm", {"vram_bytes": 21}, priority=10, residency=Residency.HARD_PIN,
                    min_resident=1))
    embed = Peer(Unit("embed", {"vram_bytes": 8}, priority=50), resident=True)
    br = HostBroker([Device("h/gpu0", "h", capacity={"vram_bytes": 24})], [llm, embed],
                    clock=lambda: 1000.0, ledger=led, snapshot_store=store)
    br.plan_and_apply([])
    rows = [r for r in led.read() if r["decision"] in ("load", "evict", "grant", "defer")]
    assert rows, "the HARD_PIN floor should have produced a plan"
    assert all(r.get("snapshot", "").startswith("sha256:") for r in rows)
    assert all(validate(r) == [] for r in rows)
    # The candidate rows now say what each unit weighed and where that came from.
    assert any("footprint" in c["reason"] and "(declared)" in c["reason"]
               for r in rows for c in r["candidates"])
    out = replay(rows, store)
    assert out["plans"] == 1 and out["matched"] == 1 and out["mismatched"] == 0


def test_a_yield_is_recorded_for_its_request_and_replays(tmp_path):
    from livestack_node.planner import Request
    led = JsonlLedger(str(tmp_path / "host.jsonl"))
    store = SnapshotStore(str(tmp_path / "snaps"))

    class Busy(Peer):
        def placements(self):
            return [Placement("llm", self.device_id, loaded_at=0, busy=True, can_yield=True)]

    br = HostBroker([Device("h/gpu0", "h", capacity={"vram_bytes": 24})],
                    [Busy(Unit("llm", {"vram_bytes": 21}, priority=110)),
                     Peer(Unit("image", {"vram_bytes": 20}, priority=30))],
                    clock=lambda: 1000.0, ledger=led, snapshot_store=store)
    br.plan_and_apply([Request("r1", "image", created_at=500.0, wait_budget_s=900.0)])
    rows = list(led.read())
    asked, = [r for r in rows if r["decision"] == "yield"]
    assert validate(asked) == [] and asked["kind"] == "llm"
    assert asked["request"]["request_id"] == "r1"
    out = replay(rows, store)
    assert out["matched"] == 1 and out["mismatched"] == 0, out


def test_a_row_without_a_snapshot_is_counted_not_matched(tmp_path):
    out = replay([{"decision": "load", "kind": "x", "ts": 1.0}], SnapshotStore(str(tmp_path)))
    assert out["rows_without_snapshot"] == 1 and out["matched"] == 0


def test_every_world_field_survives_a_round_trip():
    """2026-12-03: host RAM, leases, held bytes and load times were written and never read
    back, so replays of host-RAM deferrals came out as grants. Every field is set here, so a
    new WorldState field without a way back fails this test."""
    import dataclasses
    from livestack_node.planner import PlannerPolicy, Request
    dev = Device("h/g0", "h", capacity={"vram_bytes": 24e9}, reserved={"vram_bytes": 1e9})
    u = Unit("flux", {"vram_bytes": 20e9, "ram_bytes": 28e9}, attributes={"class": "imagegen"},
             footprint_by_cards={2: {"vram_bytes": 40e9}})
    world = WorldState(
        devices=(dev,), units={"flux": u, "inkling": Unit("inkling", {"vram_bytes": 10e9})},
        placements=(Placement("inkling", "h/g0", loaded_at=1.0, last_busy_at=2.0),),
        requests=(Request(id="r1", kind="flux", owner="o", created_at=3.0),),
        now=10.0, last_evicted_at={"inkling": 4.0}, demand={"flux": 2.0},
        measured_free={"h/g0": {"vram_bytes": 3e9}}, hosts={"h": {"ram_bytes": 12e9}},
        host_reserve={"h": {"ram_bytes": 1e9}}, device_leases={"h/g0": {"state": "shared"}},
        held={"h/g0": {"vram_bytes": 2e9}}, load_s={"flux": 509.0})
    unset = [f.name for f in dataclasses.fields(WorldState)
             if getattr(world, f.name) == (f.default if f.default is not dataclasses.MISSING
                                           else f.default_factory() if f.default_factory is not dataclasses.MISSING else object())]
    assert unset == [], f"set every field in this test: {unset}"
    back, pol = world_from_json(world_to_json(world, PlannerPolicy()))
    for f in dataclasses.fields(WorldState):
        assert world_to_json(back)["world"][f.name] == world_to_json(world)["world"][f.name], f.name
    assert plan(back, pol).actions == plan(world, PlannerPolicy()).actions


def test_a_measured_figure_per_card_count_survives_and_replays_the_same_plan():
    """xc-tower 2026-12-04: footprint_by_cards came back keyed "1", the planner looks up 1, so a
    unit measured at 2.1 GB was charged its 6.4 GB declaration and a grant replayed as a defer."""
    from livestack_node.planner import Device, Placement, Request, Unit, WorldState, plan
    from livestack_node.snapshots import plan_signature, world_from_json, world_to_json
    GB = 1e9
    dev = Device("gpu0", "h", {"vram_bytes": 25.7 * GB}, reserved={"vram_bytes": 2 * GB})
    units = {k: Unit(k, {"vram_bytes": 6.4 * GB}, priority=30, footprint_by_cards={1: {"vram_bytes": 2.1 * GB}})
             for k in ("a", "b", "c")}
    units["new"] = Unit("new", {"vram_bytes": 3.2 * GB}, priority=30)
    w = WorldState(devices=(dev,), units=units, now=100.0,
                   placements=tuple(Placement(k, "gpu0", loaded_at=0.0, served=True, last_busy_at=99.5)
                                    for k in ("a", "b", "c")),
                   requests=(Request("r", "new", created_at=100.0),))
    back, _ = world_from_json(world_to_json(w))
    assert back.units["a"].footprint_by_cards == {1: {"vram_bytes": 2.1 * GB}}
    assert plan_signature(plan(back)) == plan_signature(plan(w))


def _worlds(n):
    return [WorldState(devices=_world().devices, units=_world().units, now=float(i)) for i in range(n)]


def test_the_store_is_bounded_by_file_count_too(tmp_path):
    # zz-joe 2026-12-04: 345,971 small snapshots stayed under the byte cap and were never pruned.
    s = SnapshotStore(str(tmp_path), max_bytes=10**12, max_files=3)
    s.PRUNE_EVERY_S = 0
    for w in _worlds(6):
        s.put(w)
    assert len(os.listdir(tmp_path)) == 3


def test_pruning_runs_at_most_once_a_minute_not_on_every_write(tmp_path, monkeypatch):
    # A prune lists and stats every file inside the plan an /admit waits on; on zz-joe each
    # admit spent over two minutes there.
    s = SnapshotStore(str(tmp_path), max_bytes=10**12)
    listed = []
    real = os.listdir

    def counting(path):
        listed.append(path)
        return real(path)
    monkeypatch.setattr(os, "listdir", counting)
    for w in _worlds(5):
        s.put(w)
    assert len(listed) == 1
