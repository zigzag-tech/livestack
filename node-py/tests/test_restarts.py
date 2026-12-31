"""Standing restart requests (restarts.py): the broker restarts itself, or a service, once the work
now running is done, and the next job cannot get in first."""
import json
import threading
import time
import types

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from livestack_node import client, drain_actions, exclusive_run, hostbroker, hostd, restarts  # noqa: E402
from livestack_node.hostbroker import HostBroker  # noqa: E402
from livestack_node.planner import Device  # noqa: E402
from test_exclusive_http import _Peer  # noqa: E402

UNIT = "livestack-hostd.service"


class Guard:
    """The linked services as `safe_restart.py` would report them."""
    def __init__(self):
        self.busy, self.error, self.deps = [], None, {"speech.service": (7, "http://speech")}

    def _dependencies(self, broker, root):
        assert root == UNIT
        return self.deps

    def must_return(self, deps):
        return deps

    def _dependent_activity(self, deps, broker):
        if self.error:
            raise RuntimeError(self.error)
        return list(self.busy)

    def dependent_work(self, broker, root):
        return self._dependent_activity(None, broker)

    def reload_pressure(self, base, broker):
        return None


class Host:
    """A broker with its web app. `start` again is the process that systemd starts next."""
    live = []

    def __init__(self, monkeypatch, tmp_path, cards=1):
        monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
        monkeypatch.setenv("LIVESTACK_DRAIN_POLL_S", "0.02")
        monkeypatch.setenv("LIVESTACK_REPLAN_INTERVAL", "0")
        monkeypatch.setattr(hostd, "ADMIT_WAIT_POLL_S", 0.02)
        monkeypatch.setattr(restarts, "QUIET_S", 0.05)
        monkeypatch.setattr(restarts, "LOOK_S", 0.02)
        monkeypatch.setattr(restarts, "PAUSE_S", 0.3)
        self.guard, self.orders, self.cards, self.broker = Guard(), [], cards, None
        Host.live.append(self)
        monkeypatch.setattr(restarts, "load_guard", lambda: self.guard)
        monkeypatch.setattr(drain_actions, "own_service", lambda: UNIT)
        monkeypatch.setattr(drain_actions, "systemctl", lambda args: self.orders.append(args) or
                            types.SimpleNamespace(returncode=0, stderr=""))
        self.start()

    def stop(self):
        """That process is gone: its drivers must not go on beside the next one."""
        if self.broker is not None:
            keeper = self.broker.gate.__self__
            keeper.tick = lambda: None
            time.sleep(.05)
            keeper.drains.records.clear()

    def start(self):
        self.stop()
        peers = [_Peer(f"http://n{i}", f"unit{i}", resident=False) for i in range(self.cards)]
        for i, p in enumerate(peers):
            p.device_id = f"gpu{i}"
        self.broker = HostBroker([Device(p.device_id, "node_d", capacity={"vram_bytes": 24_000}, reserved={"vram_bytes": 0})
                                  for p in peers], peers, clock=time.monotonic)
        self.http = TestClient(hostd.build_app(self.broker), raise_server_exceptions=False)

    def body(self, rid, card="gpu0", owner=None, **more):
        return {"id": rid, "owner": owner or rid, "exclusive_device": True, "selector": {"device_id": card}, "min_free_bytes": 20_000,
                "wait_timeout_s": 5, "ttl_seconds": 60, **more}

    def lease(self, rid, **more):
        return self.http.post("/admit", json=self.body(rid, **more)).json()

    def release(self, grant):
        assert self.http.post(f"/lease/{grant['lease_id']}/release").json()["ok"]

    def ask(self, **more):
        r = self.http.post("/yakgrid/restarts", json={"by": "ops", "why": "new release", **more})
        assert r.status_code == 200, r.text
        return r.json()

    def row(self, rid):
        return next(r for r in self.http.get("/yakgrid/restarts").json()["restarts"] if r["id"] == rid)

    def until(self, rid, *states, s=8):
        end = time.time() + s
        while (row := self.row(rid))["state"] not in states:
            assert time.time() < end, row
            time.sleep(.01)
        while "restarting" in states and row["state"] == "restarting" and not self.orders:
            assert time.time() < end
            time.sleep(.01)
        return row


@pytest.fixture(autouse=True)
def _stop_all():
    yield
    while Host.live:
        Host.live.pop().stop()


@pytest.fixture
def host(monkeypatch, tmp_path):
    return Host(monkeypatch, tmp_path)


def later(fn, *a, **k):
    out = {}
    t = threading.Thread(target=lambda: out.update(got=fn(*a, **k)), daemon=True)
    t.start()
    return t, out


def test_it_waits_restarts_and_lets_the_line_in_again(host):
    job = host.lease("train-1")
    r = host.ask()
    assert r["state"] == "waiting" and "train-1 on gpu0" in r["says"]
    time.sleep(.15)
    assert host.row(r["id"])["state"] == "waiting" and not host.orders
    assert host.http.get("/yakgrid/admissions").json()["draining"] is None           # nothing is fenced meanwhile
    assert host.http.post(f"/lease/{job['lease_id']}/heartbeat").json()["restart_wanted"]["why"] == "new release"
    old, answer = later(host.lease, "train-2", wait_s=30)                            # an older client, in line
    time.sleep(.1)
    host.release(job)
    host.until(r["id"], "restarting")
    old.join(5)
    assert host.orders == [["--no-block", "restart", UNIT]]
    got = answer["got"]
    assert not got["granted"] and got["retry_after_s"] and "new release" in got["reason"] and got["at_most_s"] >= got["about_s"]
    host.start()                                                                    # systemd starts the next process
    # Somebody else is quicker, but the turn is train-2's, whose client comes back under a new id.
    quick, second = later(host.lease, "quick", wait_s=10)
    time.sleep(.2)
    assert not second
    back = host.lease("train-2b", owner="train-2", wait_s=10)
    assert back["granted"]
    row = host.until(r["id"], "done")
    assert "runs from" in row["said"]
    host.release(back)
    quick.join(5)
    assert second["got"]["granted"]
    host.release(second["got"])
    assert not host.http.get("/yakgrid/admissions").json()["restarts"]


def test_no_claim_gets_between_the_end_of_a_job_and_the_hold(host, monkeypatch):
    """Whoever is quickest: a lease that ends, by release or by lapsing, is never followed by another."""
    monkeypatch.setenv("LIVESTACK_DRAIN_POLL_S", "3600")       # the driver never helps: the claims themselves must see it
    for turn in range(12):
        host.start()
        keeper = host.broker.gate.__self__
        job = host.lease(f"job-{turn}")
        r = host.ask()
        began = []
        begin = host.broker.exclusive_store.begin
        monkeypatch.setattr(host.broker.exclusive_store, "begin", lambda *a: [begin(*a), began.append(a[0])][0])
        claims = [later(host.lease, f"next-{turn}-{i}", wait_s=1.0) for i in range(4)]
        shares = [later(lambda: host.http.post("/yakgrid/gpu/share", json={"device_id": "gpu0", "owner": "s", "vram_bytes": 1000}).json())]
        time.sleep(.02 * (turn % 4))
        if turn % 2:
            host.release(job)
        else:                                                  # its holder is dead: it lapses
            with host.broker.exclusive_store._transaction():
                host.broker.exclusive_store._db.execute("UPDATE device_leases SET expires_at = 0 WHERE lease_id = ?", (job["lease_id"],))
        for t, _ in claims + shares:
            t.join(10)
        assert not began and not any(o["got"]["granted"] for _, o in claims + shares)
        assert host.row(r["id"])["state"] == "holding"
        keeper.cancel(r["id"], "ops")


def test_a_new_client_is_told_at_once_and_keeps_its_turn(host, monkeypatch, capsys):
    """`exclusive_run` of this release, against the broker's real answers across the restart."""
    host.guard.busy = ["speech.service: 1 request(s) in flight"]
    r = host.ask()
    host.guard.busy = []
    host.until(r["id"], "holding", "restarting")
    down = {"until": 0.0}

    def dial(base, method, path, headers=None, body=None, timeout=None, **_):
        if time.time() < down["until"]:
            raise ConnectionRefusedError("restarting")
        doc = json.loads(body)
        doc.pop("wait_timeout_s", None)
        answer = host.http.post(path, json={**doc, "wait_timeout_s": 5} if path == "/admit" else doc)
        text = answer.text.replace('"retry_after_s":5', '"retry_after_s":0.05')
        return answer.status_code, {}, text.encode()
    monkeypatch.setattr(client.transport, "dial", dial)
    monkeypatch.setattr(client, "_post", lambda url, body, token=None: json.loads(dial("", "POST", url.removeprefix("http://b"), body=json.dumps(body))[2]))
    monkeypatch.setattr(exclusive_run, "_post", client._post)
    monkeypatch.setattr(exclusive_run.signal, "signal", lambda *a: None)
    t, out = later(exclusive_run.run, ["true"], device_id="gpu0", owner="me", broker="http://b", min_free_bytes=20_000, wait_seconds=30)
    host.until(r["id"], "restarting")
    time.sleep(.2)
    assert t.is_alive()
    down["until"] = time.time() + .5
    host.start()
    t.join(15)
    assert out["got"] == 0
    said = [json.loads(x) for x in capsys.readouterr().err.splitlines() if x.startswith("{")]
    assert [x["state"] for x in said][:2] == ["held", "exclusive"] and "new release" in said[0]["reason"]


def test_a_client_cut_off_by_a_crash_asks_again_but_an_absent_broker_is_an_error(monkeypatch):
    answers = [ConnectionResetError("cut"), ConnectionRefusedError("down"), {"granted": True, "device_id": "g", "lease_id": "l"}]
    seen = []

    def dial(base, method, path, headers=None, body=None, timeout=None, **_):
        seen.append(json.loads(body)["id"])
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return 200, {}, json.dumps(a).encode()
    monkeypatch.setattr(client.transport, "dial", dial)
    ask = dict(owner_id="o", brokers=["http://b"], exclusive_device=True, device_id="g", min_free_bytes=1, queue_wait_s=20)
    monkeypatch.setattr(client.time, "sleep", lambda s, sleep=time.sleep: sleep(min(s, .01)))
    assert client._admit(**ask)[0]["granted"] and len(seen) == 3 and len(set(seen)) == 1
    from urllib.error import URLError
    answers[:] = [URLError(ConnectionRefusedError("down"))]
    with pytest.raises(client.LeaseLost):
        client._admit(**ask)


def test_asked_twice_is_one_request_and_it_can_be_cancelled(host):
    job = host.lease("job")
    a, b = host.ask(expires_s=100), host.ask(by="other", expires_s=5000)
    assert a["id"] == b["id"] and b["already"] and not a["already"]
    assert b["asked_by"] == ["ops", "other"] and b["expires"] > a["expires"]
    url = f"/yakgrid/restarts/{a['id']}/cancel"
    assert host.http.post(url, json={"by": "stranger"}).status_code == 409
    assert host.http.post(url, json={"by": "other"}).json()["state"] == "cancelled"
    assert "restart_wanted" not in host.http.post(f"/lease/{job['lease_id']}/heartbeat").json()
    host.release(job)
    assert host.lease("next")["granted"] and not host.orders
    for bad in ({}, {"by": "x"}, {"by": "x", "why": "y", "expires_s": -1}, {"by": "x", "why": "y", "hold_s": 9e9}, {"by": "x", "why": "y", "expires_s": True}):
        assert host.http.post("/yakgrid/restarts", json=bad).status_code == 400
    assert host.http.post("/yakgrid/restarts", json={"by": "x", "why": "y", "service": "sshd"}).status_code == 404


def test_cancelled_during_the_hold_the_line_moves_on(host):
    host.guard.busy = ["speech.service: busy"]
    job = host.lease("job")
    r = host.ask()
    host.broker.gate.__self__.book.rows[r["id"]]["waits_for"] = [w for w in r["waits_for"] if not w["id"].startswith("service:")]
    host.release(job)
    host.until(r["id"], "holding")
    t, out = later(host.lease, "next", wait_s=10)
    time.sleep(.1)
    host.broker.plan_and_apply([])
    assert not out and host.http.get("/yakgrid/capacity").json()["cards"][0]["leased"] == "restarting"
    host.http.post(f"/yakgrid/restarts/{r['id']}/cancel", json={"by": "ops"})
    t.join(5)
    assert out["got"]["granted"]
    assert host.http.get("/yakgrid/admissions").json()["draining"] is None


def test_a_job_that_never_ends_lets_the_request_lapse_and_says_so(host):
    host.lease("forever")
    r = host.ask(expires_s=.2)
    row = host.until(r["id"], "expired")
    assert "not restarted" in row["said"] and "forever on gpu0" in row["said"] and not host.orders


def test_endless_short_jobs_on_two_cards_cannot_starve_it(monkeypatch, tmp_path):
    """The cards are never free together. Once the jobs of the start have ended, no new one begins."""
    host = Host(monkeypatch, tmp_path, cards=2)
    stop, ran = threading.Event(), []

    def series(card, lag):
        time.sleep(lag)
        n = 0
        while not stop.is_set():
            g = host.lease(f"{card}-{n}", card=card, wait_s=.2)
            if g["granted"]:
                ran.append(card)
                time.sleep(.3)
                host.release(g)
            n += 1
    threads = [later(series, "gpu0", 0)[0], later(series, "gpu1", .15)[0]]
    time.sleep(.6)
    r = host.ask()
    host.until(r["id"], "restarting")
    assert not host.broker.exclusive_store.active() and len(set(ran)) == 2
    stop.set()
    for t in threads:
        t.join(5)


def test_a_long_job_that_began_meanwhile_costs_one_bounded_hold(monkeypatch, tmp_path):
    host = Host(monkeypatch, tmp_path, cards=2)
    first = host.lease("first")
    r = host.ask(hold_s=.3)
    long = host.lease("long", card="gpu1")
    assert long["granted"]                                      # another card is not kept idle meanwhile
    host.release(first)
    host.until(r["id"], "holding")
    row = host.until(r["id"], "waiting")
    assert "long on gpu1" in row["tried"][0]
    assert host.lease("next", wait_s=2)["granted"]
    host.release(host.broker.exclusive_store.active("gpu0")[0])
    time.sleep(.4)                                              # the pause is over: the next round waits for `long`
    assert host.row(r["id"])["state"] == "waiting" and "long on gpu1" in host.row(r["id"])["says"]
    host.release(long)
    host.until(r["id"], "restarting")


def test_a_shared_job_is_waited_for_and_none_begins_in_the_hold(host):
    ask = {"device_id": "gpu0", "owner": "browser", "vram_bytes": 3000}
    g = host.http.post("/yakgrid/gpu/share", json=ask).json()
    assert g["granted"]
    r = host.ask()
    assert "browser on part of gpu0" in r["says"]
    beat = host.http.post(f"/lease/{g['lease_id']}/heartbeat", json={"shared": ask}).json()
    assert beat["ok"] and beat["restart_wanted"]["id"] == r["id"]
    host.guard.busy = ["speech.service: busy"]
    host.release(g)
    host.until(r["id"], "holding")
    refused = host.http.post("/yakgrid/gpu/share", json=ask).json()
    assert refused["granted"] is False and refused["held"] and refused["lease_id"] is None
    # The runner of a program that is at work takes its claim up again (its broker restarted).
    beat = host.http.post("/lease/shared-lease-x/heartbeat", json={"shared": ask}).json()
    assert beat["ok"]


@pytest.mark.parametrize("flaw", ["error", "busy"])
def test_what_the_guard_cannot_read_or_finds_busy_is_never_restarted(host, flaw):
    setattr(host.guard, flaw, "no unique listener" if flaw == "error" else ["speech.service: 1 request(s) in flight"])
    r = host.ask(hold_s=.2)
    if flaw == "error":
        assert "cannot read the linked services" in r["says"]
    keeper = host.broker.gate.__self__
    keeper.book.rows[r["id"]]["waits_for"] = []                 # patience is out
    host.until(r["id"], "holding")
    row = host.until(r["id"], "waiting")
    assert ("no unique listener" if flaw == "error" else "in flight") in row["tried"][0] and not host.orders
    host.guard.error, host.guard.busy = None, []
    host.until(r["id"], "restarting")


def test_a_service_at_work_is_let_finish_before_anything_is_held(host):
    host.guard.busy = ["speech.service: 1 request(s) in flight"]
    r = host.ask()
    time.sleep(.2)
    assert host.row(r["id"])["state"] == "waiting" and "in flight" in host.row(r["id"])["says"]
    assert host.lease("meanwhile")["granted"]
    host.guard.busy = []
    host.until(r["id"], "holding")


def test_a_model_load_is_told_to_ask_again_but_a_leaseholders_own_is_not(monkeypatch, tmp_path):
    host = Host(monkeypatch, tmp_path, cards=2)
    first = host.lease("first")
    r = host.ask()
    second = host.lease("second", card="gpu1")
    host.release(first)
    host.until(r["id"], "holding")
    load = host.http.post("/admit", json={"kind": "unit0", "owner": "speech", "id": "load-1", "wait_s": 5}).json()
    assert load["granted"] is False and load["draining"] and load["retry_after_s"]      # what every facade asks again on
    own = host.http.post("/admit", json={"kind": "unit1", "owner": "second", "device_lease_id": second["lease_id"]}).json()
    assert own["granted"], own
    assert host.row(r["id"])["state"] == "holding"


def test_a_crash_or_reboot_meets_a_request_for_the_broker_and_keeps_one_for_a_service(host):
    host.lease("job")
    r = host.ask()
    host.broker.peers[0]._snap = {"service": "yakgrid-image.service"}
    s = host.ask(service="yakgrid-image")
    assert s["id"] != r["id"] and s["scope"] == "node"
    host.guard.error = "still starting"
    monkey = drain_actions.node_busy
    try:
        drain_actions.node_busy = lambda url, timeout=5.0: ["1 request(s) in flight"]
        host.start()
        assert host.row(r["id"])["state"] == "done" and "started anew" in host.row(r["id"])["said"]
        assert host.row(s["id"])["state"] == "waiting" and not host.orders
    finally:
        drain_actions.node_busy = monkey


def test_a_linked_service_that_stays_away_is_a_failure(host, monkeypatch):
    r = host.ask()
    host.until(r["id"], "restarting")
    host.guard.deps = {}
    host.start()
    row = host.row(r["id"])
    assert row["state"] == "verifying"
    host.broker.gate.__self__.book.rows[r["id"]]["verify_until"] = 0
    assert "speech.service not back" in host.until(r["id"], "failed")["said"]


def test_an_order_systemd_refuses_or_forgets_lifts_the_hold(host, monkeypatch):
    monkeypatch.setattr(drain_actions, "systemctl", lambda args: types.SimpleNamespace(returncode=1, stderr="sudo: a password is required"))
    r = host.ask()
    assert "password" in host.until(r["id"], "failed")["said"]
    assert host.lease("next")["granted"]
    host.release(host.broker.exclusive_store.active()[0])
    monkeypatch.setattr(drain_actions, "systemctl", lambda args: types.SimpleNamespace(returncode=0, stderr=""))
    monkeypatch.setattr(restarts, "STUCK_S", .2)
    r = host.ask()
    assert "still runs" in host.until(r["id"], "failed")["said"]
    assert host.lease("next-2")["granted"]
    assert host.http.get("/yakgrid/admissions").json()["draining"] is None


@pytest.mark.parametrize("code", [-15, 143])
def test_the_stop_that_ends_systemctl_first_is_no_refusal(host, monkeypatch, code):
    """Seen with a real systemd: the restart had begun and the request was recorded as failed."""
    monkeypatch.setattr(drain_actions, "systemctl", lambda args: host.orders.append(args) or types.SimpleNamespace(returncode=code, stderr=""))
    r = host.ask()
    host.until(r["id"], "restarting")
    time.sleep(.1)
    assert host.row(r["id"])["state"] == "restarting"
    host.start()
    assert host.until(r["id"], "done")


def test_a_service_is_restarted_by_an_ordinary_drain_once_idle(host, monkeypatch):
    busy = [["1 request(s) in flight"]]
    monkeypatch.setattr(drain_actions, "node_busy", lambda url, timeout=5.0: list(busy[0]))
    monkeypatch.setattr(drain_actions, "probe", lambda url, timeout=5.0: {"ready": True})
    host.broker.peers[0]._snap = {"service": "yakgrid-image.service"}
    host.http.post("/admit", json={"kind": "unit0", "owner": "x"})              # the broker has seen the node
    host.lease("training")                                                       # not that service's work
    r = host.ask(service="yakgrid-image")
    time.sleep(.15)
    assert host.row(r["id"])["state"] == "waiting" and "in flight" in host.row(r["id"])["says"] and not host.orders
    busy[0] = []
    host.until(r["id"], "done")
    assert host.orders == [["restart", "yakgrid-image.service"]]


def test_a_drain_somebody_opened_by_hand_goes_first(host):
    job = host.lease("job")
    r = host.ask()
    d = host.http.post("/yakgrid/drain", json={"reason": "by hand"}).json()
    host.release(job)
    time.sleep(.15)
    assert host.row(r["id"])["state"] == "waiting" and not host.orders
    host.http.delete(f"/yakgrid/drain/{d['drain_id']}")
    host.until(r["id"], "restarting")


def test_the_file_older_facades_read_never_holds_a_state_they_refuse(host, tmp_path):
    """`drains.serving_fence` of every release answers 503 on a state it does not know."""
    from livestack_node.drains import CLOSED, OPEN, serving_fence
    job = host.lease("job")
    r = host.ask()
    assert not (tmp_path / "drains.json").exists() or json.loads((tmp_path / "drains.json").read_text()) == []
    host.release(job)
    host.until(r["id"], "restarting")
    rows = json.loads((tmp_path / "drains.json").read_text())
    assert rows and all(d["state"] in OPEN + CLOSED for d in rows)
    assert serving_fence("http://n0", "unit0") is None         # a broker's restart leaves a resident model serving


def test_linked_services_take_no_new_callers_in_the_hold_and_do_again_when_it_is_lifted(host, monkeypatch):
    from livestack_node.drains import serving_fence
    monkeypatch.setattr(restarts, "PAUSE_S", 60.0)
    host.guard.deps = {"llm.service": (7, "http://127.0.0.1:8188"), "voice.service": (8, "sidecar://127.0.0.1:9")}
    llm, other = "http://100.64.0.9:8188/livestack", "http://100.64.0.9:8204/livestack"
    job = host.lease("job")
    r = host.ask(hold_s=1.5)
    assert serving_fence(llm, "qwen") is None               # nobody is sent away while the job runs
    host.guard.busy = ["llm.service: 2 in flight"]          # begun meanwhile
    host.release(job)
    host.until(r["id"], "holding")
    end = time.time() + 1
    while serving_fence(llm, "qwen") is None:
        assert time.time() < end
        time.sleep(.01)
    assert serving_fence(llm, "qwen")["retry_after_s"] == 5
    assert serving_fence(other, "klein") is None            # stays up through the restart
    host.until(r["id"], "waiting")                          # they never ended: the hold is lifted
    assert serving_fence(llm, "qwen") is None and not host.orders


def test_it_is_on_the_fleet_page_in_faults_and_with_the_other_brokers(host):
    host.lease("job")
    r = host.ask()
    for doc in (host.http.get("/yakgrid/faults").json(), host.http.get("/peers").json(), host.http.get("/yakgrid/admissions").json()):
        assert [x["id"] for x in doc["restarts"]] == [r["id"]]
    host.broker.peer_faults["other"] = {"restarts": [{"id": "restart-far", "says": "restart of the broker on other"}, "junk"]}
    assert [x["id"] for x in host.broker.fleet_view()["restarts"]] == [r["id"], "restart-far"]
    from pathlib import Path
    assert "fleet.restarts" in (Path(hostd.__file__).parent / "ui.html").read_text()


def test_a_turn_is_not_kept_for_ever(host, monkeypatch):
    monkeypatch.setattr(hostbroker, "PLACE_KEPT_S", .3)
    b = host.broker
    b.keep_place("gone", "gone", ["gpu0"], b._now() - 100)
    began = time.monotonic()
    assert host.lease("next", wait_s=10)["granted"] and .2 < time.monotonic() - began < 5


def test_a_broker_that_has_not_read_its_nodes_yet_says_ask_again(host, monkeypatch):
    """The callers a restart sent away are back within seconds."""
    answer = host.lease("early", card="gpu9", wait_s=5)
    assert answer["granted"] is False and answer["not_ready"] and answer["retry_after_s"]
    monkeypatch.setenv("LIVESTACK_STARTUP_GRACE_S", "0")
    assert "retry_after_s" not in host.lease("late", card="gpu9", wait_s=5)


def test_the_command(host, monkeypatch, capsys):
    import urllib.request

    class Opener:
        def open(self, req, timeout):
            import io
            path = req.full_url.removeprefix("http://b")
            r = host.http.request(req.get_method(), path, content=req.data, headers={"content-type": "application/json"})
            if r.status_code >= 400:
                raise urllib.error.HTTPError(req.full_url, r.status_code, "x", {}, io.BytesIO(r.content))
            return io.BytesIO(r.content)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: Opener())
    run = lambda *a: restarts.main([*a, "--broker", "http://b"])      # noqa: E731
    host.lease("job")
    assert run("wanted") == 1 and run("list") == 0
    assert run("ask", "--by", "me", "--why", "new release") == 0
    assert run("wanted") == 0
    out = capsys.readouterr().out
    rid = next(w for w in out.split() if w.startswith("restart-"))
    assert "job on gpu0" in out
    assert run("cancel", rid, "--by", "you") == 2 and run("cancel", rid, "--by", "me") == 0
    assert run("wanted") == 1
