"""Durable, scoped drains with owner notification (openspec yakgrid-drain-restart 2.1/2.4).

A unit or node drain fences only its kinds and survives a broker restart; a broker drain
is closed by the restart it was for; owners of work in scope are told when it starts and
when it ends."""
import json
import threading
import time

import pytest

pytest.importorskip("fastapi")

from livestack_node.planner import Device, Load, Unit, WorldState, plan  # noqa: E402
from test_hostd_admit_wait import _Broker, _client  # noqa: E402

PAINT = {"kind": "flux", "owner": "agent:a_painter"}
TALK = {"kind": "inkling", "owner": "agent:a_talker"}


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    monkeypatch.setenv("LIVESTACK_DRAIN_POLL_S", "0.02")
    return tmp_path


def _wait_state(c, drain_id, state):
    for _ in range(300):
        got = c.get(f"/yakgrid/drain/{drain_id}").json()["state"]
        if got == state:
            return got
        time.sleep(0.02)
    return got


def _wait_inflight(c, n=1):
    for _ in range(200):
        if c.get("/yakgrid/admissions").json()["in_progress"] == n:
            return
        time.sleep(0.01)
    raise AssertionError("admission never arrived")


def test_a_unit_drain_fences_only_its_kind_and_waits_for_it(ledger, monkeypatch):
    broker = _Broker(grant_after=10 ** 9)
    slow = broker.plan_and_apply
    broker.plan_and_apply = lambda reqs, last: (time.sleep(0.6) if reqs[0].kind == "flux" else None,
                                                slow(reqs, last))[1]
    c = _client(monkeypatch, broker)
    painting = threading.Thread(target=lambda: c.post("/admit", json={**PAINT, "wait_s": 0}))
    painting.start()
    _wait_inflight(c)
    d = c.post("/yakgrid/drain", json={"scope": "unit", "target": "flux", "reason": "new release"}).json()
    assert d["state"] == "fencing" and d["in_progress"] == 1 and d["kinds"] == ["flux"]
    fenced = c.post("/admit", json=PAINT).json()
    assert fenced["draining"] and fenced["drain_id"] == d["drain_id"] and fenced["retry_after_s"]
    assert "draining" not in c.post("/admit", json=TALK).json()       # another kind passes
    painting.join(5)
    assert _wait_state(c, d["drain_id"], "drained") == "drained"
    done = c.delete(f"/yakgrid/drain/{d['drain_id']}?outcome=done").json()
    assert done["state"] == "done" and "draining" not in c.post("/admit", json=PAINT).json()


def test_a_unit_drain_survives_a_broker_restart_and_a_broker_drain_is_closed_by_it(ledger, monkeypatch):
    c = _client(monkeypatch, _Broker(grant_after=0))
    unit = c.post("/yakgrid/drain", json={"scope": "unit", "target": "flux"}).json()
    whole = c.post("/yakgrid/drain", json={"scope": "broker", "reason": "release"}).json()
    assert c.get(f"/yakgrid/drain/{whole['drain_id']}").json()["state"] == "drained"
    assert _wait_state(c, unit["drain_id"], "drained") == "drained"
    c2 = _client(monkeypatch, _Broker(grant_after=0))                  # the restarted broker
    assert c2.get(f"/yakgrid/drain/{whole['drain_id']}").json()["state"] == "done"
    assert c2.get(f"/yakgrid/drain/{unit['drain_id']}").json()["state"] == "drained"
    assert c2.post("/admit", json=PAINT).json()["draining"]           # still fenced
    assert c2.post("/admit", json=TALK).json()["granted"]


def test_a_broker_that_went_down_mid_drain_records_it_interrupted(ledger, monkeypatch):
    # An admission being planned (a waiting one is sent to ask again and would not hold it).
    broker = _Broker(grant_after=10 ** 9)
    slow = broker.plan_and_apply
    broker.plan_and_apply = lambda reqs, last: (time.sleep(0.8), slow(reqs, last))[1]
    c = _client(monkeypatch, broker)
    t = threading.Thread(target=lambda: c.post("/admit", json={**PAINT, "wait_s": 0}))
    t.start()
    _wait_inflight(c)
    d = c.post("/yakgrid/drain", json={"scope": "broker"}).json()
    assert d["state"] == "fencing"
    c2 = _client(monkeypatch, _Broker(grant_after=0))
    assert c2.get(f"/yakgrid/drain/{d['drain_id']}").json()["state"] == "interrupted"
    t.join(5)


def test_owners_in_scope_are_told_when_it_starts_and_when_it_ends(ledger, monkeypatch, tmp_path):
    out = tmp_path / "told.jsonl"
    monkeypatch.setenv("LIVESTACK_DRAIN_NOTIFY_CMD", f"cat >> {out}; echo >> {out}")
    broker = _Broker(grant_after=10 ** 9)
    slow = broker.plan_and_apply
    broker.plan_and_apply = lambda reqs, last: (time.sleep(0.5), slow(reqs, last))[1]
    c = _client(monkeypatch, broker)
    t = threading.Thread(target=lambda: c.post("/admit", json={**PAINT, "wait_s": 0}))
    t.start()
    _wait_inflight(c)
    d = c.post("/yakgrid/drain", json={"scope": "unit", "target": "flux", "reason": "release"}).json()
    c.post("/admit", json={**PAINT, "owner": "agent:a_late"})          # refused while fenced
    t.join(5)
    c.delete(f"/yakgrid/drain/{d['drain_id']}?outcome=done")
    for _ in range(200):
        told = [json.loads(l) for l in out.read_text().splitlines() if l.strip()] if out.exists() else []
        if len(told) == 2:
            break
        time.sleep(0.01)
    assert [(m["event"], m["owners"]) for m in told] == [
        ("drain-started", ["agent:a_painter"]),
        ("drain-ended", ["agent:a_late", "agent:a_painter"])]
    assert told[1]["drain"]["state"] == "done" and told[1]["drain"]["reason"] == "release"


def test_a_node_drain_fences_the_kinds_that_node_serves(ledger, monkeypatch):
    from livestack_node.planner import Unit
    from livestack_node.unit_catalog import UnitCatalog
    broker = _Broker(grant_after=0)
    broker.catalog = UnitCatalog()
    broker.catalog.observe([("flux", Unit("flux", {"vram_bytes": 1}, attributes={"class": "imagegen"}), "h", "http://h:8300/livestack"),
                            ("inkling", Unit("inkling", {"vram_bytes": 1}, attributes={"class": "llm"}), "h", "http://h:8188/livestack")])
    c = _client(monkeypatch, broker)
    d = c.post("/yakgrid/drain", json={"scope": "node", "target": "http://h:8300/livestack"}).json()
    assert d["kinds"] == ["flux"]
    assert c.post("/admit", json=PAINT).json()["draining"] and c.post("/admit", json=TALK).json()["granted"]
    assert c.post("/yakgrid/drain", json={"scope": "node", "target": "http://nobody"}).status_code == 404
    assert c.post("/yakgrid/drain", json={"scope": "card", "target": "h/0"}).status_code == 400


def test_device_leases_has_its_own_cheap_route(ledger, monkeypatch):
    broker = _Broker(grant_after=0)
    broker.exclusive_store = type("S", (), {"active": lambda self: [{"device_id": "g0", "state": "exclusive",
                                                                      "owner": "trainer"}]})()
    c = _client(monkeypatch, broker)
    assert c.get("/yakgrid/device-leases").json() == {
        "device_leases": [{"device_id": "g0", "state": "exclusive", "owner": "trainer"}],
        "out_of_service": {}}


def test_a_node_drain_also_finds_kinds_the_catalog_does_not_hold(ledger, monkeypatch):
    """polyasr's units carry no attributes, so the catalog lists none of them."""
    broker = _Broker(grant_after=0)
    broker.peer_units = {("asr", "http://h:8766/livestack"): object(),
                         ("align", "http://h:8766/livestack"): object(),
                         ("flux", "http://h:8300/livestack"): object()}
    c = _client(monkeypatch, broker)
    d = c.post("/yakgrid/drain", json={"scope": "node", "target": "http://h:8766/livestack/"}).json()
    assert d["kinds"] == ["align", "asr"]


def test_a_node_drain_waits_for_work_already_admitted_on_the_node(ledger, monkeypatch):
    """A painting admitted minutes ago holds no admission at the broker; the node knows."""
    from livestack_node import drain_actions as da
    busy = {"now": ["1 request(s) in flight"]}
    monkeypatch.setattr(da, "node_busy", lambda url, timeout=5.0: list(busy["now"]))
    broker = _Broker(grant_after=0)
    broker.peer_units = {("flux", "http://h:8300/livestack"): object()}
    c = _client(monkeypatch, broker)
    d = c.post("/yakgrid/drain", json={"scope": "node", "target": "http://h:8300/livestack"}).json()
    time.sleep(0.2)
    rec = c.get(f"/yakgrid/drain/{d['drain_id']}").json()
    assert rec["state"] == "fencing" and rec["node_busy"] == ["http://h:8300/livestack: 1 request(s) in flight"]
    fenced = c.post("/admit", json=PAINT).json()
    assert fenced["draining_node"] == "http://h:8300/livestack"
    busy["now"] = []
    assert _wait_state(c, d["drain_id"], "drained") == "drained"


def test_a_fenced_admission_is_a_deferral_in_the_decision_ledger(ledger, monkeypatch):
    broker = _Broker(grant_after=0)
    emitted = []
    broker.ledger, broker.emitter, broker.emitter_id = object(), "host", "h"
    broker._emit = emitted.append
    c = _client(monkeypatch, broker)
    d = c.post("/yakgrid/drain", json={"scope": "unit", "target": "flux"}).json()
    c.post("/admit", json=PAINT)
    assert [(e.decision, e.kind, e.request["drain_id"]) for e in emitted] == [("defer", "flux", d["drain_id"])]


def test_a_request_waiting_for_room_is_told_to_ask_again_when_a_drain_begins(ledger, monkeypatch):
    """It is not work in progress; holding it would fence the whole host for its wait."""
    broker = _Broker(grant_after=10 ** 9)
    c = _client(monkeypatch, broker)
    answer = {}
    t = threading.Thread(target=lambda: answer.update(c.post("/admit", json={**PAINT, "wait_s": 60}).json()))
    t.start()
    _wait_inflight(c)
    d = c.post("/yakgrid/drain", json={"scope": "broker", "reason": "release"}).json()
    t.join(5)
    assert answer["draining"] and answer["drain_id"] == d["drain_id"] and answer["retry_after_s"]
    assert _wait_state(c, d["drain_id"], "drained") == "drained"


LLM = {"requires": {"class": "llm", "aa_index>=": 20}, "owner": "account:hub"}


class _Fleet(_Broker):
    """Answers `/admit` with the real planner over one empty card."""

    def __init__(self, **units):
        super().__init__(grant_after=0)
        self._last_units = {k: Unit(kind=k, footprint={"vram_bytes": 10}, attributes=a) for k, a in units.items()}
        self.loaded = []

    def plan_and_apply(self, requests, _last):
        self.passes += 1
        p = plan(WorldState(devices=(Device(id="gpu0", host_id="h", capacity={"vram_bytes": 30}),),
                            units=self._last_units, requests=tuple(requests), now=time.monotonic()))
        self.loaded += [a.kind for a in p.of(Load)]
        return p


def _drain(c, kind):
    return c.post("/yakgrid/drain", json={"scope": "unit", "target": kind, "reason": "video first"}).json()


@pytest.mark.parametrize("wait_s", [0, 5])
def test_a_requirement_never_loads_a_drained_unit(ledger, monkeypatch, wait_s):
    broker = _Fleet(qwen={"class": "llm", "aa_index": 25})
    c = _client(monkeypatch, broker)
    d = _drain(c, "qwen")
    began = time.monotonic()
    out = c.post("/admit", json={**LLM, "wait_s": wait_s}).json()
    assert out["draining"] and out["drain_id"] == d["drain_id"] and not out["granted"]
    assert time.monotonic() - began < 2                       # told at once, not at the end of its wait
    assert broker.loaded == []
    c.delete(f"/yakgrid/drain/{d['drain_id']}?outcome=done")
    c.post("/admit", json=LLM)
    assert broker.loaded == ["qwen"]                          # the same request loads it once lifted


def test_a_requirement_goes_to_the_unit_that_is_not_drained(ledger, monkeypatch):
    broker = _Fleet(qwen={"class": "llm", "aa_index": 25}, spare={"class": "llm", "aa_index": 30})
    c = _client(monkeypatch, broker)
    _drain(c, "qwen")
    assert "draining" not in c.post("/admit", json=LLM).json()
    assert broker.loaded == ["spare"]
