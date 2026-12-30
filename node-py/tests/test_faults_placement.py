"""What a fault changes for work: placement, leases, plans, running programs, and the input of a moved job."""
import json
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from livestack_node import exclusive_run, gpu_need, gpu_run, host_run, hostd
from livestack_node import fault_detectors as fd
from livestack_node.hostbroker import HostBroker, _how_unreached
from livestack_node.planner import Grant, Request, Unit
from test_hostbroker import FakePeer

GB = 1 << 30
A, B = "box/aaaaaaaa", "box/bbbbbbbb"


def hard(broker, device, text="Xid 120"):
    broker.faults.observe(f"device:{device}", "xid", False, "xid", text, sure=True, hard=True)


def peer(device, kind="llm", resident=False):
    p = FakePeer("box", device, Unit(kind, {"vram_bytes": 10 * GB}, priority=1), resident=resident)
    p.device_memory = lambda: {"vram_bytes": 24 * GB}
    p.device_capacity = lambda: {"vram_bytes": 24 * GB}
    return p


@pytest.fixture(autouse=True)
def alone(monkeypatch, tmp_path):
    """Its own lease store, and no reconcile loop planning behind the test's back."""
    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path / "ledger"))
    (tmp_path / "ledger").mkdir()
    monkeypatch.setenv("LIVESTACK_REPLAN_INTERVAL", "0")


@pytest.fixture
def two():
    b = HostBroker(peers=[peer(A, resident=True), peer(B)], default_capacity={"vram_bytes": 24 * GB, "reserved": 0}, clock=time.monotonic,
                   grant_hold_s=0)
    b.host_id = "box"
    b.faults.host = "box"
    b.faults.cards = {A: {"uuid": "GPU-a", "pci": "1"}, B: {"uuid": "GPU-b", "pci": "2"}}
    b.outcomes = fd.Outcomes(b.faults)
    return b


def ask(broker, kind="llm"):
    p = broker.plan_and_apply([Request("r", kind, "me")])
    return next((g.device_id for g in p.of(Grant)), None)


def test_only_the_broken_card_leaves_the_world_and_its_copy_does_not_count(two):
    assert ask(two) == A                            # resident there
    hard(two, A)
    assert {d.id for d in two.snapshot().devices} == {B}
    assert ask(two) == B and ("warm", "llm") in two.peers[1].calls


def test_a_card_in_suspicion_still_works(two):
    two.faults.observe(f"device:{A}", "driver", False, "driver-hung", "slow")
    assert ask(two) == A


def test_a_host_short_of_disk_answers_from_what_is_loaded_and_loads_nothing(two):
    for _ in range(3):
        two.faults.observe("host:box", "disk", False, "disk", "0.1 GiB free", confirm_s=0)
    assert ask(two) == A
    two.peers[0]._resident = False
    two._resident_at.clear(); two._last_good.clear()
    assert ask(two) is None


def test_a_fenced_service_leaves_its_card_to_the_others(two):
    two.peers[0]._resident = False
    two.faults.observe(f"service:{A}/llm", "outcomes", False, "jobs-fail-here", "3 in a row", sure=True)
    assert ask(two) == B
    assert {d.id for d in two.snapshot().devices} == {A, B}


def test_a_nodes_stand_in_name_for_the_dead_card_is_not_a_new_card(two):
    two.faults.cards = {A: {}}
    two.peers = [peer("box/gpu0")]
    assert {d.id for d in two.snapshot().devices} == {"box/gpu0"}
    hard(two, A)
    assert not two.snapshot().devices


def test_an_exclusive_request_is_refused_at_once_with_the_reason(two):
    hard(two, A)
    began = time.monotonic()
    got = two.acquire_exclusive(Request("x", "", "me"), A, GB, queue_wait_s=600)
    assert not got["granted"] and got["reason"].startswith("device_fault") and "Xid 120" in got["reason"]
    assert time.monotonic() - began < 1
    assert two.acquire_exclusive(Request("y", "", "me"), B, GB)["granted"]


@pytest.mark.parametrize("held", [True, False])
def test_a_request_already_waiting_is_let_go_when_the_card_fails(two, held):
    if held:                                        # in line behind another lease
        assert two.acquire_exclusive(Request("first", "", "other"), B, GB)["granted"]
    else:                                           # draining: the card never shows enough memory
        two.peers[1].device_memory = lambda: {"vram_bytes": 0}
    got = {}
    t = threading.Thread(target=lambda: got.update(two.acquire_exclusive(Request("x", "", "me"), B, GB, 600, queue_wait_s=600)))
    t.start()
    time.sleep(0.3)
    hard(two, B)
    t.join(5)
    assert not t.is_alive() and not got["granted"] and "device_fault" in json.dumps(got)


# -- the endpoints ------------------------------------------------------------
@pytest.fixture
def web(two):
    two.link_peers = []
    two.fault_watch = fd.FaultWatch(two.faults, [])
    return two, TestClient(hostd.build_app(two))


def test_the_plan_names_the_broken_card_and_chooses_the_other(web):
    b, client = web
    b.plan_and_apply([])
    b.faults.cards = {A: {"uuid": "GPU-a", "pci": "1"}, B: {"uuid": "GPU-b", "pci": "2"}}
    before = client.post("/harmony/gpu/plan", json={"owner": "me", "need": {"vram_gib": 5}}).json()
    hard(b, before["chosen"]["device"])
    after = client.post("/harmony/gpu/plan", json={"owner": "me", "need": {"vram_gib": 5}}).json()
    assert after["chosen"]["device"] not in (None, before["chosen"]["device"])
    row = next(r for r in after["ranked"] if r["device"] == before["chosen"]["device"])
    assert "Xid 120" in row["why_not"] and "waits" not in row


def test_a_held_admission_is_answered_when_every_card_for_it_is_out(web):
    b, client = web
    hard(b, A); hard(b, B)
    began = time.monotonic()
    got = client.post("/admit", json={"kind": "llm", "owner": "me", "wait_s": 60}).json()
    assert not got["granted"] and "out of service" in got["reason"] and time.monotonic() - began < 10


def test_faults_can_be_seen_claimed_reported_and_returned(web):
    b, client = web
    url = "/harmony/faults"
    assert client.get(url).json()["parts"] == []
    assert client.post(url, json={"action": "repair", "part": "host:box", "by": "a", "why": "driver"}).status_code == 200
    second = client.post(url, json={"action": "repair", "part": "host:box", "by": "b", "why": "driver"})
    assert second.status_code == 409 and "a has had host:box for repair" in second.json()["detail"]
    assert client.get("/peers").json()["faults"]["host:box"]["person"]["by"] == "a"
    assert client.get("/fleet").json()["faults"][0]["part"] == "host:box"
    client.post(url, json={"action": "return", "part": "host:box", "by": "a", "why": "done"})
    got = client.post(url, json={"action": "report", "part": f"device:{A}", "by": "histo", "why": "loss is NaN; right on another card"})
    assert got.json()["kind"] == "wrong-result" and got.json()["state"] == "fenced"
    assert A in client.get("/harmony/device-leases").json()["out_of_service"]
    assert client.post(url, json={"action": "return", "part": f"device:{A}", "by": "a", "why": "x"}).status_code == 409
    for body in ({"action": "retire", "part": "gpu", "by": "a", "why": "x"}, {"action": "erase", "part": f"device:{A}", "by": "a", "why": "x"},
                 {"action": "retire", "part": f"device:{A}", "why": "x"}):
        assert client.post(url, json=body).status_code == 409
    assert client.post(url, json={"action": "return", "part": f"device:{A}", "by": "a", "why": "x", "without_proof": True}).status_code == 200


def test_the_work_a_card_did_before_its_fault_is_listed(web):
    b, client = web
    got = b.acquire_exclusive(Request("job-1", "", "training"), B, GB)
    b.exclusive_release(got["lease_id"])
    b.faults.recheck = b.work_done
    hard(b, B)
    for _ in range(100):
        doc = client.get("/harmony/faults/work", params={"part": f"device:{B}"}).json()
        if doc["at_fence"]:
            break
        time.sleep(0.02)
    assert [(w["owner"], w["request_id"]) for w in doc["work"]] == [("training", "job-1")] and doc["at_fence"]
    assert abs(doc["work"][0]["from"] - time.time()) < 60


def test_a_program_on_a_card_that_fails_is_told_and_keeps_its_lease(web):
    b, client = web
    got = b.acquire_exclusive(Request("job-1", "", "training"), B, GB)
    assert got["granted"], got
    lease = got["lease_id"]
    assert client.post(f"/lease/{lease}/heartbeat", json={}).json() == {"ok": True}
    hard(b, B)
    beat = client.post(f"/lease/{lease}/heartbeat", json={}).json()
    assert beat["ok"] is True and beat["device_fault"]["hard"] is True and b.exclusive_store.active(B)


def test_the_broker_starts_and_serves_with_a_dead_gpu(tmp_path, monkeypatch):
    book = tmp_path / "faults-box.json"
    book.write_text(json.dumps({"cards": {A: {"uuid": "GPU-a", "pci": "1"}}, "parts": {}}))
    b = hostd.build_broker([], device_meters={A: 0})
    b.host_id, b.dispatch = "box", True
    b.link_peers = []
    b.peers[0]._meter = lambda: time.sleep(60)      # torch inside the driver
    watch = hostd.watch_faults(b, path=str(book), log=lambda *_: None)
    gpu = next(d for d in watch.detectors if isinstance(d, fd.GpuDetector))
    gpu.host, gpu.run = "box", lambda *_: (6, "No devices were found", "")
    began = time.monotonic()
    b.snapshot()
    assert time.monotonic() - began < 15
    clock = [time.time()]
    b.faults.clock = lambda: clock[0]
    for _ in range(6):
        gpu.check()
        clock[0] += 15
    client = TestClient(hostd.build_app(b))
    assert "No devices" in client.get("/harmony/faults").json()["parts"][0]["out"]
    assert client.get("/harmony/capacity").json()["cards"][0]["out"] and not b.snapshot().devices
    assert client.post("/harmony/gpu/facts", json={}).json()["cpus"]        # CPU work still finds this host


# -- the ranking -------------------------------------------------------------
def advert(host, *cards, **over):
    return {"host": host, "cards": list(cards), "hosts": {host: {"ram_bytes": 64 * GB}}, **over}


def card(device, residents=(), **over):
    return {"device": device, "host": device.split("/")[0], "capacity": {"vram_bytes": 24 * GB}, "placed": {"vram_bytes": 20 * GB if residents else 0},
            "measured_free": {"vram_bytes": 4 * GB if residents else 24 * GB}, "residents": list(residents), "leased": None, **over}


FACTS = {h: {"os": "linux", "gpus": {"0": "GPU-" + h}, "runner": {}} for h in "abc"}


def test_a_copy_on_a_dead_card_does_not_let_the_last_live_one_be_evicted():
    live = advert("a", card("a/0", ["llm"]))
    dead = {"device": "b/0", "host": "b", "out": "Xid 79", "residents": ["llm"]}
    row = gpu_need.rank({"vram_gib": 20}, [live, advert("b", dead)], FACTS, "me")
    assert next(r for r in row if r["device"] == "a/0")["why_not"] == "holds the fleet's only resident llm"
    both = gpu_need.rank({"vram_gib": 20}, [live, advert("b", card("b/0", ["llm"]))], FACTS, "me")
    assert both[0]["fits"]


def test_reservations_are_what_they_were():
    rows = gpu_need.rank({"vram_gib": 20}, [advert("a", card("a/0")), advert("b", card("b/0"))], FACTS, "me", {"a/0": "histo-reader"})
    assert rows[0]["device"] == "b/0" and next(r for r in rows if r["device"] == "a/0")["why_not"] == "reserved for histo-reader"


def test_a_host_out_of_service_takes_no_host_run():
    fine = advert("a")
    report = {"a": (dict(fine, out="repair by x"), {"cpus": 8, "runner": {}}), "b": (advert("b"), {"cpus": 4, "runner": {}})}
    rows = host_run.rank_hosts({"ram_gib": 1, "cpus": 1, "paths": []}, report)
    assert [r["host"] for r in rows if r["fits"]] == ["b"] and rows[1]["why_not"] == "repair by x"


# -- links -------------------------------------------------------------------
def test_the_ways_a_broker_does_not_answer_are_told_apart(monkeypatch):
    import socket
    from livestack_node.hostbroker import _http
    closed = socket.socket(); closed.bind(("127.0.0.1", 0)); port = closed.getsockname()[1]; closed.close()
    silent = socket.socket(); silent.bind(("127.0.0.1", 0)); silent.listen(1)
    def how(url):
        with pytest.raises(Exception) as e:
            _http(url, timeout=0.5)
        return _how_unreached(e.value, url)
    assert how(f"http://127.0.0.1:{port}/peers") == "refused"
    assert how(f"http://127.0.0.1:{silent.getsockname()[1]}/peers") == "hung"
    silent.close()
    # A dead host's connect times out with the same bare TimeoutError as a stuck broker's read.
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(TimeoutError("timed out")))
    assert _how_unreached(TimeoutError("timed out"), "http://10.0.0.9:8799") == "unreachable"


def test_a_host_found_down_costs_a_plan_nothing(web, monkeypatch):
    b, client = web
    asked = []
    b.link_peers = ["far=http://far:8799"]
    monkeypatch.setattr(hostd, "_http_json", lambda url, timeout=5: asked.append(url) or advert("far"))
    monkeypatch.setattr(hostd, "_post_json", lambda url, body, timeout=30.0: asked.append(url) or {"host": "far"})
    for _ in range(3):
        b.faults.observe("host:far", "link", False, "unreachable", "by two", confirm_s=0)
    doc = client.post("/harmony/gpu/plan", json={"owner": "me", "need": {"vram_gib": 5}}).json()
    assert not asked and doc["unreachable"][0]["gap"] == "out-of-service"


# -- gpu_run --------------------------------------------------------------------
def go(statuses, **kw):
    tried = []

    def attempter(choice, broker, **job):
        tried.append(choice["device"])
        return statuses[len(tried) - 1]
    rows = lambda *_: {"ranked": [{"device": d, "host": d[0], "fits": True, "evicts": []} for d in ("a/0", "b/0")], "asked": "http://x:1"}
    return gpu_run.run(["b"], "me", {"vram_gib": 1}, wait_seconds=100, planner=rows, attempter=attempter,
                       sleep=lambda _s: None, clock=lambda: 0.0, **kw), tried


def test_a_program_that_lost_its_card_is_repeated_only_when_its_caller_said_so():
    assert go([(True, 76), (True, 0)]) == (76, ["a/0"])
    assert go([(True, 76), (True, 0)], repeatable=True) == (0, ["a/0", "b/0"])


def test_a_lost_connection_is_never_a_second_copy(capsys):
    assert go([(True, 255), (True, 0)], repeatable=True) == (255, ["a/0"])
    assert "may still be running" in capsys.readouterr().err


SCRIPT = """
import os, sys
from livestack_node import gpu_run
seen = []
def argv(address, script): return ['/bin/sh', '-c', script]
gpu_run._argv = argv
def remote(choice, unit, *, marker, command, **_):
    if choice['device'] == 'a/0': return 'cat >/dev/null; exit 75'      # ssh and systemd-run read it all, then the card refuses
    if choice['device'] == 'b/0': return 'head -c 10 >/dev/null; exit 75'
    return 'echo ' + marker + ' >&2; exec ' + command[0]
gpu_run.remote_script = remote
gpu_run.plan = lambda *a, **k: {'ranked': [dict(device=d, host='h', fits=True, evicts=[]) for d in ('a/0', 'b/0', 'c/0')], 'asked': 'http://127.0.0.1:1'}
gpu_run.run.__kwdefaults__['planner'] = gpu_run.plan
sys.argv = ['gpu_run', '--owner', 'me', '--vram-gib', '1', '--max-seconds', '9', '--broker', 'x', '--', *sys.argv[1:]]
gpu_run.main()
"""


def test_every_attempt_gets_the_whole_input():
    data = os.urandom(3_000_000)
    got = subprocess.run([sys.executable, "-c", SCRIPT, "sha256sum"], input=data, capture_output=True, timeout=60,
                         env={**os.environ, "PYTHONPATH": os.path.dirname(os.path.dirname(gpu_run.__file__))})
    import hashlib
    assert got.returncode == 0, got.stderr
    assert got.stdout.split()[0].decode() == hashlib.sha256(data).hexdigest()


def test_an_input_that_never_ends_does_not_hold_the_job():
    child = subprocess.Popen([sys.executable, "-c", SCRIPT.replace("cat >/dev/null; ", "").replace("head -c 10 >/dev/null; ", ""), "true"], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env={**os.environ, "PYTHONPATH": os.path.dirname(os.path.dirname(gpu_run.__file__))})
    try:
        assert child.wait(timeout=30) == 0          # while its input is still open
    finally:
        child.kill(); child.communicate()


# -- the program's side ---------------------------------------------------------
def lease(monkeypatch, answers):
    sent = []

    def post(url, body):
        sent.append((url.rsplit("/", 1)[-1], body))
        return answers(sent) if url.endswith("/heartbeat") else {"ok": True}
    monkeypatch.setattr(exclusive_run, "_admit", lambda *a, **k: ({"granted": True, "device_id": "a/0", "lease_id": "l"}, "http://b"))
    monkeypatch.setattr(exclusive_run, "_post", post)
    monkeypatch.setattr(exclusive_run, "FAULT_SETTLE_S", 0)
    return sent


def runs(code, beat=.05):
    return exclusive_run.run([sys.executable, "-c", code], device_id="a/0", owner="me", broker="http://b", min_free_bytes=1, heartbeat_seconds=beat)


FAULT = {"ok": True, "device_fault": {"device_id": "a/0", "reason": "Xid 120", "hard": True}}


def test_a_card_that_fails_under_a_program_is_reported_and_the_program_not_killed(monkeypatch, tmp_path, capfd):
    done = tmp_path / "done"
    sent = lease(monkeypatch, lambda s: {"ok": True} if len(s) == 1 else FAULT)
    assert runs(f"import time; time.sleep(.8); open({str(done)!r},'w')") == 76
    assert done.exists() and "recheck" in capfd.readouterr().err and sent[-1][0] == "release"


def test_a_crash_the_broker_explains_a_moment_later_is_device_lost(monkeypatch):
    lease(monkeypatch, lambda s: {"ok": True} if len(s) == 1 else FAULT)
    assert runs("raise SystemExit(1)", beat=50) == 76


def test_an_ordinary_failure_keeps_its_status_and_is_counted_once(monkeypatch):
    sent = lease(monkeypatch, lambda s: {"ok": True})
    assert runs("raise SystemExit(3)", beat=50) == 3
    told = [b for u, b in sent if u == "faults"]
    assert len(told) == 1 and told[0]["ok"] is False and told[0]["part"] == "device:a/0" and told[0]["job"].startswith("run:me:")
    assert exclusive_run.job_name("me", ["sh", "-c", "echo harmony-gpu-started-harmony-gpu-1; x"]) == \
        exclusive_run.job_name("me", ["sh", "-c", "echo harmony-gpu-started-harmony-gpu-2; x"])


# -- brokers of an older release in the same fleet --------------------------------
OLD_PEERS = {"peers": [], "links": {"c": 3.0}}


def fleet(monkeypatch, b, docs):
    """``docs``: host -> what its GET /peers answers, or an exception."""
    from livestack_node import hostbroker
    b.link_peers = [f"{h}=http://{h}:8799" for h in docs]

    def http(url, body=None, timeout=5, headers=None):
        doc = docs[url.split("//")[1].split(":")[0]]
        if isinstance(doc, Exception):
            raise doc
        return doc
    monkeypatch.setattr(hostbroker, "_http", http)
    b.faults.clock = clock = type("C", (), {"t": time.time(), "__call__": lambda self: self.t})()
    watch = fd.HostDetector(b.faults, lambda: list(docs), lambda: b.reach, lambda: {h: d.get("reach") or {} for h, d in b.peer_faults.items()})

    def run(times=15):
        for _ in range(times):
            b.measure_links()
            watch.check()
            clock.t += 20
    return run


DOWN = OSError(113, "No route to host")


def test_an_old_broker_is_healthy_and_does_not_stop_the_others_from_calling_a_host_down(two, monkeypatch):
    new = {"host_id": "b", "boot_id": "x", "faults": {}, "reach": {"dead": "unreachable", "old": "ok"}, "outcomes": [], "cards": 1}
    run = fleet(monkeypatch, two, {"old": {"host_id": "old", **OLD_PEERS}, "b": new, "dead": DOWN})
    run()
    assert "unreachable" in two.faults.out("host:dead")
    assert not two.faults.out("host:old") and not two.faults.out("service:old/harmony-broker")


def test_with_only_old_brokers_around_nobody_is_accused(two, monkeypatch):
    run = fleet(monkeypatch, two, {"old": {"host_id": "old", **OLD_PEERS}, "old2": {"host_id": "old2", **OLD_PEERS}, "dead": DOWN})
    run()
    assert not two.faults.view()                    # the first host upgraded has no second witness yet
    two.fault_watch = None


def test_a_claim_on_a_host_with_an_old_broker_is_written_into_new_plans(web, monkeypatch):
    b, client = web
    b.plan_and_apply([])
    b.link_peers = ["old=http://old:8799"]
    b.reach["old"] = {"how": "ok"}
    big = {**advert("old", card("old/0")), "engines": []}
    monkeypatch.setattr(hostd, "_http_json", lambda url, timeout=5: json.loads(json.dumps(big)))
    monkeypatch.setattr(hostd, "_post_json", lambda url, body, timeout=30.0: {"host": "old", "os": "linux", "gpus": {"0": "GPU-o"}, "runner": {}})
    ask = {"owner": "me", "need": {"vram_gib": 23}}
    row = lambda: next(r for r in client.post("/harmony/gpu/plan", json=ask).json()["ranked"] if r["device"] == "old/0")
    assert row()["fits"]
    client.post("/harmony/faults", json={"action": "repair", "part": "host:old", "by": "ada", "why": "fan"})
    assert not row()["fits"] and "repair by ada" in row()["why_not"]
    mine = client.get("/harmony/capacity").json()
    rows = host_run.rank_hosts({"ram_gib": 1, "cpus": 1, "paths": []}, {"box": (mine, {"cpus": 1, "runner": {}}), "old": (big, {"cpus": 9, "runner": {}})})
    assert "ada" in next(r for r in rows if r["host"] == "old")["why_not"]


# -- together with shared cards and quiet runs ------------------------------------------
def test_a_shared_program_is_told_of_the_fault_and_new_shares_are_refused(web):
    b, client = web
    share = {"device_id": B, "owner": "shot", "vram_bytes": GB}
    lease = client.post("/harmony/gpu/share", json=share).json()
    assert lease["granted"], lease
    beat = lambda: client.post(f"/lease/{lease['lease_id']}/heartbeat", json={"shared": share}).json()
    assert "device_fault" not in beat()
    hard(b, B)
    assert beat()["device_fault"]["hard"] and beat()["ok"]
    assert client.post("/harmony/gpu/share", json=share).status_code == 400


def test_a_shared_jobs_failure_is_not_held_against_the_card(monkeypatch):
    sent = lease(monkeypatch, lambda s: {"ok": True})
    monkeypatch.setattr(exclusive_run, "share", lambda *a: ({"granted": True, "device_id": "a/0", "lease_id": "l"}, "http://b"))
    for code in ("raise SystemExit(3)", "raise SystemExit(75)", ""):
        exclusive_run.run([sys.executable, "-c", code], device_id="a/0", owner="me", broker="http://b", min_free_bytes=1, shared=True)
    assert [b["ok"] for u, b in sent if u == "faults"] == [True]


def test_a_quiet_run_whose_card_fails_goes_to_another(capsys):
    import io
    tried = []

    def attempter(choice, broker, *, report, stdout, **job):
        tried.append(choice["device"])
        report.update({"exit": 0, "verdict": "quiet"})
        return (True, 76) if len(tried) == 1 else (True, 0)
    rows = lambda *_, share: {"ranked": [{"device": d, "host": d[0], "fits": True, "evicts": [], "share": share} for d in ("a/0", "b/0")], "asked": "http://x:1"}
    got = gpu_run.run_quiet(["b"], "me", {"vram_gib": 1}, quiet={}, wait_seconds=100, planner=rows, attempter=attempter,
                            out=io.BytesIO(), sleep=lambda _s: None, clock=lambda: 0.0)
    assert (got, tried) == (0, ["a/0", "b/0"]) and '"device-lost"' in capsys.readouterr().err


def test_a_note_is_history_and_changes_nothing(web):
    b, client = web
    url = "/harmony/faults"
    body = {"action": "note", "part": f"device:{A}", "by": "me", "why": "halted on driver 620; 10 min test passed on 595", "at": 1798570000}
    got = client.post(url, json=body).json()
    assert got["state"] == "healthy" and got["out"] is None and not b.device_out(A)
    assert client.get(url).json()["parts"][0]["state"] == "healthy" and b.faults.view()[0]["history"][0]["at"] == 1798570000
    assert client.post(url, json={**body, "at": 9e12}).status_code == 409


# -- everybody learns at once ----------------------------------------------------------------
def test_a_change_is_told_and_read_again_and_a_lost_message_costs_one_round(two, monkeypatch):
    from livestack_node import hostbroker
    said = {"host_id": "far", "faults": {"host:far": {"state": "fenced", "out": "0.5 GiB free", "person": None}}, "reach": {}}
    sent = []

    def http(url, body=None, timeout=5, headers=None):
        if url.endswith("/changed"):
            sent.append((url, body))
            raise OSError(404, "an old broker")
        return json.loads(json.dumps(said))
    monkeypatch.setattr(hostbroker, "_http", http)
    two.link_peers = ["far=http://far:1"]
    two.measure_links()
    assert two.device_out("far/0") == "0.5 GiB free"
    rev = two.fault_rev
    said["faults"] = {}
    client = TestClient(hostd.build_app(two))
    assert client.post("/harmony/faults/changed", json={"host": "stranger"}).json() == {"ok": False}
    assert client.post("/harmony/faults/changed", json={"host": "far"}).json() == {"ok": True} and two.fault_hints == {"far"}
    two.measure_links(only={"far"})             # what the message leads to, or else the next round
    assert two.device_out("far/0") is None and two.fault_rev > rev
    two.faults.changed = two.fault_moved
    hard(two, A)
    assert two.fault_changed.is_set() and two.replan.is_set()
    two.tell_faults()
    assert sent == [("http://far:1/harmony/faults/changed", {"host": "box"})]


def test_an_answer_asked_for_earlier_does_not_undo_a_later_one(two, monkeypatch):
    from livestack_node import hostbroker
    first, slow = threading.Event(), threading.Event()

    def http(url, body=None, timeout=5, headers=None):
        if not first.is_set():
            first.set()
            slow.wait(5)
            return {"host_id": "far", "faults": {"host:far": {"state": "fenced", "out": "old news"}}}
        return {"host_id": "far", "faults": {}}
    monkeypatch.setattr(hostbroker, "_http", http)
    two.link_peers = ["far=http://far:1"]
    late = threading.Thread(target=two.measure_links)
    late.start()
    first.wait(5)
    two.measure_links()
    slow.set()
    late.join()
    assert two.device_out("far/0") is None


def test_what_a_host_said_earlier_does_not_hold_back_what_it_offers_now(web, monkeypatch):
    b, client = web
    b.plan_and_apply([])
    b.link_peers, b.reach["up"], b.reach["old"] = ["up=http://up:1", "old=http://old:1"], {"how": "ok"}, {"how": "ok"}
    b.peer_faults["up"] = {"faults": {"device:up/0": {"state": "fenced", "out": "driver-hung"}, "host:up": {"state": "fenced", "out": "disk"}}}
    monkeypatch.setattr(hostd, "_http_json", lambda url, timeout=5: {**advert(url.split("//")[1].split(":")[0], card(url.split("//")[1].split(":")[0] + "/0")), "engines": []})
    monkeypatch.setattr(hostd, "_post_json", lambda url, body, timeout=30.0: {"host": url.split("//")[1].split(":")[0], "os": "linux", "gpus": {"0": "GPU-o"}, "runner": {}})
    rows = {r["device"]: r for r in client.post("/harmony/gpu/plan", json={"owner": "me", "need": {"vram_gib": 23}}).json()["ranked"]}
    assert rows["up/0"]["fits"] and rows["old/0"]["fits"]


def test_a_card_that_came_back_is_offered_before_the_next_plan(web):
    b, client = web
    b.faults.changed = b.fault_moved
    b.faults.observe(f"device:{A}", "driver", False, "driver-hung", "x", sure=True)
    b.plan_and_apply([])
    ask = lambda: next(r for r in client.post("/harmony/gpu/plan", json={"owner": "me", "need": {"vram_gib": 1}}).json()["ranked"] if r["device"] == A)
    assert ask()["out"]
    b.faults.act(f"device:{A}", "return", "me", "fine")
    b.faults.clock = lambda: time.time() + 30
    b.faults.tick()
    assert "out" not in ask()


def test_a_waiting_program_is_woken_by_the_change_and_not_by_its_timer(web):
    b, client = web
    rev = b.fault_rev
    threading.Timer(0.3, lambda: b.fault_moved("x")).start()
    began = time.monotonic()
    assert client.get(f"/harmony/faults/wait?rev={rev}&timeout=20").json()["rev"] > rev
    assert time.monotonic() - began < 3
    slept = []
    gpu_run.wait_for_change({"asked": "http://127.0.0.1:9", "rev": 1}, 10, slept.append)
    gpu_run.wait_for_change({"asked": "http://127.0.0.1:9"}, 10, slept.append)      # an older broker
    assert [round(s) for s in slept] == [10, 10]


def test_a_job_waits_for_a_host_that_is_restarting(capsys):
    answers = [{"ranked": [], "unreachable": [{"host": "b", "gap": "unreachable"}]},
               {"ranked": [{"device": "b/0", "host": "b", "fits": True, "evicts": []}], "asked": None}]
    got = gpu_run.run(["x"], "me", {"vram_gib": 1}, wait_seconds=100, planner=lambda *_a: answers.pop(0),
                      attempter=lambda *a, **k: (True, 0), sleep=lambda _s: None, clock=lambda: 0.0)
    assert got == 0 and "waiting for b" in capsys.readouterr().err
    with pytest.raises(ValueError, match="can ever"):
        gpu_run.run(["x"], "me", {"vram_gib": 1}, wait_seconds=100, planner=lambda *_a: {"ranked": [], "unreachable": [{"host": "t", "gap": "old-build"}]})


def test_recheck_over_http(web, monkeypatch, tmp_path):
    b, client = web
    assert client.post("/harmony/faults/recheck").json()["parts"] == []
    d = fd.DiskDetector(b.faults, "box", str(tmp_path), run=lambda *_: (0, "", ""), usage=lambda _p: type("U", (), {"free": GB // 2}))
    b.fault_watch = fd.FaultWatch(b.faults, [d])
    try:
        b.faults.observe("host:box", "disk", False, "disk", "x", sure=True)
        doc = client.post("/harmony/faults/recheck", json={"part": "host:box"}).json()
        assert "needs 4.5 GiB more free" in doc["parts"][0]["clears"]
        assert client.post("/harmony/faults/recheck", json={"part": "rm -rf"}).status_code == 400
    finally:
        b.fault_watch = None


def test_a_broker_that_does_not_know_out_waits_for_a_card_that_will_be_back(web):
    """What an older `rank` reads: size, then `leased`. "Not measured" would end the job there."""
    b, client = web
    b.plan_and_apply([])
    client.get("/harmony/capacity")
    b.faults.observe(f"device:{A}", "driver", False, "driver-hung", "x", sure=True)
    hard(b, B)
    rows = {c["device"]: c for c in client.get("/harmony/capacity").json()["cards"]}
    assert rows[A]["capacity"]["vram_bytes"] == 24 * GB and rows[A]["leased"] and rows[A]["measured_free"] == {"vram_bytes": 0.0}
    assert rows[B]["leased"] is None and not rows[B]["returns"]
