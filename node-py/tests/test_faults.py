"""One fault record for devices, services and hosts (openspec `handle-faulty-parts`), on simulated faults."""
import json
import sys
import threading
import time

import pytest

from livestack_node import fault_detectors as fd
from livestack_node import faults, meters
from livestack_node.faults import FaultBook, Refused

UUIDS = ["GPU-539d5052-dd3b-6b8e-82ea-15babac9167b", "GPU-47a5f0db-5be3-6256-3b6f-14f1ff8742d8"]
D0, D1 = (f"box/{fd.device_suffix(u)}" for u in UUIDS)
P0, P1 = f"device:{D0}", f"device:{D1}"


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def book(clock):
    return FaultBook(clock=clock, host="box", boot_id="boot-1")


def bad(book, clock, part, times=3, step=20.0, **kw):
    for _ in range(times):
        book.observe(part, "driver", False, kw.get("kind", "driver-hung"), "no answer", **{k: v for k, v in kw.items() if k != "kind"})
        clock.t += step


def smi(answers):
    """A driver that answers per card: uuid -> recovery action, or None for a card it cannot open."""
    asked = []

    def run(argv, timeout):
        asked.append(argv)
        which = argv[argv.index("-i") + 1] if "-i" in argv else None
        if callable(answers):
            return answers(which)
        rows = {u: a for u, a in answers.items() if which in (None, u)}
        if any(a is None for a in rows.values()):
            return 9, "", "Unable to determine the device handle for GPU: Unknown Error"
        return 0, "".join(f"{u}, 00000000:0{i + 1}:00.0, {rows[u]}\n" for i, u in enumerate(UUIDS) if u in rows), ""
    run.asked = asked
    return run


# -- the state -------------------------------------------------------------
def test_one_failed_probe_takes_nothing_out(book, clock):
    assert book.observe(P0, "driver", False, "driver-hung", "slow") == "suspect"
    assert book.out(P0) is None
    clock.t += 15
    assert book.observe(P0, "driver", True) == "healthy"


def test_a_soft_fault_is_confirmed_watched_and_returns_after_a_proof(book, clock):
    bad(book, clock, P0)
    assert book.state(P0) == "fenced" and "driver-hung" in book.out(P0)
    book.observe(P0, "driver", True)
    assert book.state(P0) == "proving" and book.out(P0)
    clock.t += 301
    book.tick()
    assert book.state(P0) == "proving"              # steady, but it has computed nothing yet
    book.note_proof(P0, True, "right", by="detector", long=False)
    book.tick()
    assert book.state(P0) == "healthy" and book.out(P0) is None


def test_not_being_able_to_tell_changes_nothing(book, clock):
    for _ in range(20):
        book.observe("host:far", "link", None, "unreachable", "my own network?", confirm_s=1)
        clock.t += 60
    assert book.state("host:far") == "healthy" and not book.view()


def test_a_hard_fault_is_never_cleared_by_good_readings(book, clock):
    book.observe(P0, "xid", False, "xid", "Xid 120", sure=True, hard=True)
    for _ in range(50):
        clock.t += 3600
        book.observe(P0, "driver", True)
        book.tick()
    assert book.state(P0) == "fenced" and "waits for a person" in book.out(P0)
    with pytest.raises(Refused, match="no sustained proof"):
        book.act(P0, "return", "me", "looks fine")
    book.note_proof(P0, True, "right", by="me", long=False)
    with pytest.raises(Refused, match="no sustained proof"):
        book.act(P0, "return", "me", "the quick check passed")      # what zz-dragon's card passed, too
    book.note_proof(P0, True, "10 minutes right", by="me", long=True)
    assert book.act(P0, "return", "me", "proved for 10 min")["state"] == "proving"
    clock.t += 301
    book.tick()
    assert book.state(P0) == "healthy"


def test_a_failed_proof_is_silent_corruption_and_hard(book, clock):
    book.act(P0, "repair", "me", "suspicious numbers")
    book.note_proof(P0, False, "wrong result after 61 s", by="me", long=True)
    assert book.parts[P0]["evidence"]["proof"]["kind"] == "wrong-result"
    with pytest.raises(Refused, match="hard fault"):
        book.act(P0, "return", "me", "whatever")


def test_a_crash_while_a_card_is_in_repair_still_counts_when_it_is_returned(book, clock):
    book.act(P0, "repair", "me", "new driver")
    book.note_proof(P0, True, "10 minutes right", by="me", long=True)
    book.observe(P0, "xid", False, "xid", "Xid 120", sure=True, hard=True)      # after the proof
    with pytest.raises(Refused, match="hard fault"):
        book.act(P0, "return", "me", "proved")


def test_flapping_doubles_the_watch_and_then_waits_for_a_person(book, clock):
    watched = []
    for _ in range(4):
        bad(book, clock, P0)
        assert book.state(P0) == "fenced"
        watched.append(book.prove_s(P0, book.parts[P0]))
        book.observe(P0, "driver", True)
        if book.state(P0) != "proving":
            break
        book.note_proof(P0, True, "right", by="detector", long=False)
        clock.t += watched[-1] + 1
        book.tick()
        assert book.state(P0) == "healthy"
    assert watched == [60, 120, 240, 480] and book.state(P0) == "fenced" and "4 times in a day" in book.out(P0)
    clock.t += 3 * 86400                            # a quiet week is no proof either
    book.observe(P0, "driver", True)
    assert book.state(P0) == "fenced"
    book.act(P0, "return", "me", "new cable")
    assert book.state(P0) == "proving"


def test_the_limit_never_puts_a_watched_part_back_into_service(clock):
    book = FaultBook(clock=clock, host="box")
    bad(book, clock, P0)
    book.observe(P0, "driver", True)
    assert book.state(P0) == "proving"
    book.fenced_elsewhere = lambda _s: 9
    bad(book, clock, P0, times=4)
    assert book.state(P0) == "fenced"


def test_what_a_person_retired_stays_out_across_restarts_and_good_readings(tmp_path, clock):
    path = str(tmp_path / "f.json")
    one = FaultBook(path, clock=clock, host="box")
    one.act(P0, "retire", "ada", "given up on")
    clock.t += 90 * 86400
    two = FaultBook(path, clock=clock, host="box")
    two.observe(P0, "driver", True)
    two.tick()
    assert two.state(P0) == "retired" and "ada" in two.out(P0) and "given up on" in two.out(P0)
    two.act(P0, "return", "ada", "replaced")
    clock.t += 301
    two.tick()
    assert two.out(P0) is None


def test_who_and_why_are_required(book):
    for by, why in (("", "x"), ("me", " "), (None, "x")):
        with pytest.raises(Refused):
            book.act(P0, "retire", by, why)


def test_automatic_fencing_stops_at_its_limit_and_says_so(clock):
    said = []
    book = FaultBook(clock=clock, host="box", notify=said.append)
    book.fleet_size, book.fenced_elsewhere = (lambda _s: 6), (lambda _s: 1)
    for part in (P0, P1):
        book.observe(part, "xid", False, "xid", "Xid 79", sure=True, hard=True)
    assert book.state(P0) == "fenced" and book.state(P1) == "suspect" and book.out(P1) is None
    assert "the limit is 2" in book.parts[P1]["held_back"] and [d["event"] for d in said] == ["fenced", "held_back"]
    book.observe(P1, "xid", False, "xid", "again", sure=True, hard=True)
    assert len(said) == 2                           # told once
    book.act(P1, "retire", "me", "seen")            # a person is not limited
    assert book.out(P1)


def test_an_unwritable_or_broken_file_never_stops_the_broker(tmp_path, clock):
    book = FaultBook(str(tmp_path / "gone" / "f.json"), clock=clock)
    book.act(P0, "retire", "me", "x")
    assert book.out(P0)
    path = tmp_path / "f.json"
    path.write_text("{not json")
    assert FaultBook(str(path), clock=clock).parts == {} and (tmp_path / "f.json.bad").exists()


# -- repair and reboot are claims -------------------------------------------
def test_the_second_repairer_is_told_about_the_first(book, clock):
    book.act("host:box", "repair", "agent-a", "replacing the driver")
    with pytest.raises(Refused, match="agent-a.*replacing the driver"):
        book.act("host:box", "repair", "agent-b", "new driver")
    with pytest.raises(Refused, match="agent-a"):
        book.act("host:box", "reboot", "agent-b", "restart")
    assert book.act("host:box", "repair", "agent-b", "agreed with a", take_over=True)["person"]["by"] == "agent-b"


def test_a_planned_reboot_is_no_fault_until_it_is_late(book, clock):
    book.host_is_back("far", "boot-7")
    book.act("host:far", "reboot", "me", "new kernel", until=clock.t + 600)

    def unreachable(seconds):
        for _ in range(int(seconds / 20)):
            book.observe("host:far", "link", False, "unreachable", "by two", confirm_s=180)
            clock.t += 20
    unreachable(580)
    assert book.state("host:far") == "reboot" and "expected back" in book.out("host:far")
    assert not book.parts["host:far"]["fences"]
    unreachable(60)                                 # zz-dragon: the shutdown hung
    assert book.state("host:far") == "fenced" and "unreachable" in book.out("host:far")


def test_a_reboot_ends_when_the_host_answers_from_a_new_boot(book, clock):
    book.host_is_back("far", "boot-7")
    book.act("host:far", "reboot", "me", "new kernel")
    book.host_is_back("far", "boot-7")
    assert book.state("host:far") == "reboot"       # it has not gone down yet
    book.host_is_back("far", "boot-8")
    assert book.state("host:far") == "proving"
    clock.t += 121
    book.tick()
    assert book.state("host:far") == "healthy"


def test_a_persons_word_reaches_every_broker_and_the_newest_wins(clock):
    a, b = FaultBook(clock=clock, host="a"), FaultBook(clock=clock, host="b")
    a.act("host:c", "retire", "me", "gone for good")
    b.adopt(json.loads(json.dumps(a.published())))
    assert "gone for good" in b.out("host:c")
    clock.t += 10
    b.act("host:c", "return", "me", "it is back")
    a.adopt(b.published())
    b.adopt({"host:c": {"person": {"action": "retire", "by": "x", "why": "old", "at": clock.t - 10}}})
    assert a.state("host:c") == b.state("host:c") == "proving"
    b.adopt({"nonsense": {"person": {"action": "retire", "at": 1}}, "host:z": {"person": {"action": "rm", "at": 1}}, "host:y": 3})
    assert set(b.parts) == {"host:c"}


def test_an_older_return_does_not_undo_a_newer_fault(book, clock):
    clock.t += 100
    book.observe(P0, "xid", False, "xid", "Xid 79", sure=True, hard=True)
    book.adopt({P0: {"person": {"action": "return", "by": "me", "why": "fine", "at": clock.t - 50}}})
    assert book.state(P0) == "fenced" and book.parts[P0]["hard"]


# -- the GPU ----------------------------------------------------------------
def gpu(book, answers, clock):
    d = fd.GpuDetector(book, "box", run=smi(answers), clock=clock)
    return d


@pytest.mark.parametrize("line,fatal", [
    ("1800000001.5 box kernel: NVRM: Xid (PCI:0000:01:00): 79, pid=1, GPU has fallen off the bus.", True),
    ("1800000001.5 box kernel: NVRM: Xid (PCI:0000:01:00): 120, GSP task exception", True),
    ("1800000001.5 box kernel: NVRM: Xid (PCI:0000:01:00): 154, GPU recovery action changed from 0x0 (None) to 0x1 (GPU Reset Required)", True),
    ("1800000001.5 box kernel: NVRM: Xid (PCI:0000:01:00): 154, GPU recovery action changed from 0x1 (GPU Reset Required) to 0x0 (None)", False),
    ("1800000001.5 box kernel: NVRM: Xid (PCI:0000:01:00): 13, pid=9, name=python, Graphics Exception", False),
    ("1800000001.5 box kernel: NVRM: Xid (PCI:0000:01:00): 31, pid=9, MMU Fault", False),
    ("1800000001.5 box kernel: NVRM: Xid (PCI:0000:01:00): 999, a number nobody published", False)])
def test_only_xids_that_need_a_reset_or_a_person_fence_and_only_their_card(book, clock, line, fatal):
    d = gpu(book, {u: "None" for u in UUIDS}, clock)
    d.check()
    d.kernel_line(line)
    assert bool(book.out(P0)) is fatal and book.out(P1) is None


def test_an_xid_is_judged_once_even_when_the_log_is_read_again(book, clock):
    d = gpu(book, {u: "None" for u in UUIDS}, clock)
    d.check()
    line = f"{clock.t:.6f} box kernel: NVRM: Xid (PCI:0000:01:00): 79, x"
    d.kernel_line(line)
    book.act(P0, "return", "me", "reseated", without_proof=True)
    d.kernel_line(line)
    assert book.state(P0) == "proving"


def test_one_bad_card_of_two_is_named_and_the_other_carries_on(book, clock):
    d = gpu(book, {u: "None" for u in UUIDS}, clock)
    d.check()
    d.run = run = smi({UUIDS[0]: "None", UUIDS[1]: None})
    for _ in range(6):
        d.check()
        clock.t += 15
    assert "card-gone" in book.out(P1) and book.out(P0) is None
    run.asked.clear()
    d.check()                                       # and the crashed one is not opened again
    assert [a[a.index("-i") + 1] for a in run.asked] == [UUIDS[0]]


def test_a_vanished_card_is_missed(book, clock):
    d = gpu(book, {u: "None" for u in UUIDS}, clock)
    d.check()
    d.run = smi({UUIDS[0]: "None"})
    for _ in range(6):
        d.check()
        clock.t += 15
    assert "no longer lists" in book.out(P1) and book.out(P0) is None


def test_a_driver_that_asks_for_a_reset_is_believed_after_three_readings(book, clock):
    d = gpu(book, {UUIDS[0]: "Reset"}, clock)
    d.check()
    assert book.state(P0) == "suspect"
    clock.t += 15; d.check(); clock.t += 15; d.check()
    assert "reset-required" in book.out(P0) and not book.comes_back(P0)


def test_a_dead_gpu_at_boot_is_known_from_before(tmp_path, clock):
    path = str(tmp_path / "f.json")
    gpu(FaultBook(path, clock=clock, host="box"), {UUIDS[0]: "None"}, clock).check()
    book = FaultBook(path, clock=clock, host="box")
    d = gpu(book, lambda _w: (6, "No devices were found\n", ""), clock)
    for _ in range(6):
        d.check()
        clock.t += 15
    assert "No devices were found" in book.out(P0)


def test_a_replaced_driver_passes_by_itself(book, clock):
    d = gpu(book, {UUIDS[0]: "None"}, clock)
    d.check()
    d.run = smi(lambda _w: (18, "", "Failed to initialize NVML: Driver/library version mismatch"))
    for _ in range(5):
        d.check()
        clock.t += 15
    assert book.state(P0) == "fenced" and book.comes_back(P0) and book.loads_only(P0)


def test_an_older_driver_without_the_recovery_field(book, clock):
    def run(argv, _t):
        if "gpu_recovery_action" in argv[1]:
            return 2, 'Field "gpu_recovery_action" is not a valid field to query.\n', ""
        return 0, f"{UUIDS[0]}, 00000000:01:00.0\n", ""
    fd.GpuDetector(book, "box", run=run, clock=clock).check()
    assert set(book.cards) == {D0} and not book.parts


def test_a_hung_driver_command_is_left_behind_and_not_started_twice(tmp_path):
    ran = tmp_path / "ran"
    argv = [sys.executable, "-c", f"open({str(ran)!r},'a').write('x')\nimport time; time.sleep(30)"]
    real = meters.subprocess.Popen

    class Stuck(real):                              # a process in state D: no signal ends it
        killed = False

        def kill(self):
            self.killed = True
    meters.subprocess.Popen = Stuck
    try:
        began = time.monotonic()
        assert meters.bounded_run(argv, 1.0)[0] is None
        assert time.monotonic() - began < 5
        assert "still stuck" in meters.bounded_run(argv, 1.0)[2] and ran.read_text() == "x"
    finally:
        meters.subprocess.Popen = real
        child = meters._STUCK.pop(tuple(argv))
        real.kill(child)
        child.wait()


# -- hosts --------------------------------------------------------------------
HOSTS = ["b", "c", "d", "e"]


def host_watch(book, reach, said):
    return fd.HostDetector(book, lambda: HOSTS, lambda: {h: {"how": w} for h, w in reach.items()}, lambda: said)


def look(watch, clock, times=12, step=20):
    for _ in range(times):
        watch.check()
        clock.t += step


def test_a_host_is_down_when_a_second_broker_says_so_too(book, clock):
    reach = {"b": "ok", "c": "ok", "d": "ok", "e": "unreachable"}
    w = host_watch(book, reach, {"b": {"e": "unreachable"}, "c": {}})
    look(w, clock, times=9)
    assert book.out("host:e") is None               # 160 s
    look(w, clock, times=2)
    assert "unreachable from here and from b" in book.out("host:e")
    reach["e"] = "ok"
    look(w, clock, times=8)
    assert book.out("host:e") is None


@pytest.mark.parametrize("reach,said,why", [
    ({h: "unreachable" for h in HOSTS}, {}, "alone"),
    ({"b": "ok", "c": "unreachable", "d": "unreachable", "e": "unreachable"}, {"b": {"e": "unreachable"}}, "minority"),
    ({"b": "ok", "c": "ok", "d": "ok", "e": "unreachable"}, {"b": {"e": "unreachable"}, "c": {"e": "ok"}}, "one can reach it"),
    ({"b": "ok", "c": "ok", "d": "ok", "e": "unreachable"}, {}, "no witness")])
def test_an_observer_that_may_be_the_broken_one_accuses_nobody(book, clock, reach, said, why):
    look(host_watch(book, reach, said), clock, times=60)
    assert not [h for h in HOSTS if book.out(f"host:{h}")], why


@pytest.mark.parametrize("how,kind", [("refused", "broker-down"), ("hung", "broker-hung")])
def test_a_dead_broker_on_a_living_host_is_the_brokers_fault(book, clock, how, kind):
    look(host_watch(book, {"b": "ok", "c": "ok", "d": "ok", "e": how}, {}), clock)
    assert book.out("host:e") is None and kind in book.out("service:e/harmony-broker")


def test_a_card_fault_that_grows_into_a_host_fault_keeps_both(book, clock):
    """zz-dragon looked like this from outside: the card failed, minutes later the host was gone."""
    far = "device:e/1234abcd"
    book.observe(far, "xid", False, "xid", "Xid 120", sure=True, hard=True)
    reach = {"b": "ok", "c": "ok", "d": "ok", "e": "unreachable"}
    w = host_watch(book, reach, {"b": {"e": "unreachable"}})
    look(w, clock)
    assert book.out(far) and book.out("host:e")
    reach["e"] = "ok"
    look(w, clock)
    assert book.out("host:e") is None and "waits for a person" in book.out(far)


# -- disk, memory --------------------------------------------------------------
def test_a_full_or_read_only_disk(book, clock, tmp_path):
    usage = type("U", (), {"free": 10 ** 8})
    d = fd.DiskDetector(book, "box", str(tmp_path), run=lambda *_: (0, "", ""), usage=lambda _p: usage)
    look(d, clock, times=5)
    assert "0.09 GiB free" in book.out("host:box") and book.loads_only("host:box")
    usage.free = 10 ** 12
    look(d, clock, times=8)
    assert book.out("host:box") is None
    d.run = lambda *_: (1, "", "Traceback\nOSError: [Errno 30] Read-only file system")
    look(d, clock, times=5)
    assert "Read-only file system" in book.out("host:box")


def test_the_disk_probe_really_writes(book, tmp_path):
    d = fd.DiskDetector(book, "box", str(tmp_path), min_free=0)
    d.check()
    assert not book.parts
    d.path = str(tmp_path / "missing")
    d.check()
    assert book.state("host:box") == "suspect"


def test_memory_must_be_short_and_stalled_for_minutes(book, clock, tmp_path):
    (tmp_path / "pressure").mkdir()

    def proc(avail, full):
        (tmp_path / "meminfo").write_text(f"MemTotal: 1000 kB\nMemAvailable: {avail} kB\n")
        (tmp_path / "pressure" / "memory").write_text(f"some avg10=0 avg60=90.0 total=1\nfull avg10=0 avg60={full} avg300=0 total=1\n")
    d = fd.MemoryDetector(book, "box", str(tmp_path))
    for avail, full in ((10, 1.0), (500, 80.0)):
        proc(avail, full)
        look(d, clock)
        assert book.out("host:box") is None
    proc(10, 60.0)
    look(d, clock)
    assert "everything stalled 60%" in book.out("host:box")


# -- bad job or bad node ---------------------------------------------------------
def test_a_bad_job_that_tours_the_fleet_fences_no_card(book, clock):
    o = fd.Outcomes(book, clock)
    for n in range(8):
        for part in (P0, P1):
            o.add("run:me:broken", part, False)
            o.check()
    assert not book.out(P0) and not book.out(P1) and o.bad_jobs() == ["run:me:broken"]


def test_new_programs_that_never_worked_anywhere_accuse_no_card(book, clock):
    o = fd.Outcomes(book, clock)
    for n in range(6):                              # someone debugging, always given the best card
        o.add(f"run:me:draft-{n}", P0, False)
    o.check()
    assert book.out(P0) is None


def test_jobs_that_work_elsewhere_and_fail_here_accuse_the_card(book, clock):
    o = fd.Outcomes(book, clock)
    for job in ("a", "b"):
        o.add(job, P1, True)
    o.add("a", P0, False); o.check()
    assert book.out(P0) is None
    o.add("b", P0, False, "exit 1"); o.check()
    assert "jobs-fail-here" in book.out(P0) and book.out(P1) is None


def test_a_success_between_them_clears_the_card(book, clock):
    o = fd.Outcomes(book, clock)
    for job in ("a", "b"):
        o.add(job, P1, True)
    o.add("a", P0, False); o.add("c", P0, True); o.add("b", P0, False)
    o.check()
    assert book.out(P0) is None


def test_another_brokers_success_is_enough_to_tell_job_from_card(book, clock):
    theirs = [{"job": j, "part": "device:far/1", "ok": True, "at": clock.t} for j in ("a", "b")] + [{"job": 3}, None]
    o = fd.Outcomes(book, clock, elsewhere=lambda: theirs)
    o.add("a", P0, False); o.add("b", P0, False)
    o.check()
    assert book.out(P0)


def test_a_crash_looping_model_is_taken_off_that_card_only_and_tried_again_later(book, clock):
    part = f"service:{D0}/llm"
    o = fd.Outcomes(book, clock, other_copy=lambda *_: True)
    for _ in range(3):
        o.add("load:llm", part, False, "HTTP 500")
    o.check()
    assert "3 failures in a row" in book.out(part) and book.out(P0) is None
    clock.t += 1801
    o.check()
    clock.t += 121
    o.check(); book.tick()
    assert book.out(part) is None


def test_the_last_copy_of_a_model_is_reported_and_not_taken_out(book, clock):
    part = f"service:{D0}/llm"
    o = fd.Outcomes(book, clock)
    for _ in range(3):
        o.add("load:llm", part, False, "HTTP 500")
    o.check()
    assert book.out(part) is None and book.state(part) == "suspect" and "leave none" in book.parts[part]["held_back"]


# -- the proof -----------------------------------------------------------------------
def fake_popen(answer, seen):
    class P:
        def __init__(self, argv, **kw):
            seen.append((argv, kw["env"]["CUDA_VISIBLE_DEVICES"]))
            self.stdout = __import__("io").StringIO(answer)

        def wait(self, timeout=None):
            return 0
    return P


def settle(watch):
    for _ in range(200):
        if not watch.proving:
            return
        time.sleep(0.01)
    raise AssertionError("the proof did not end")


def test_a_soft_fault_is_proved_by_the_watch_and_a_hard_one_never(book, clock):
    seen = []
    w = fd.FaultWatch(book, [], popen=fake_popen('{"ok": true, "detail": "right"}\n', seen))
    book.cards = {D0: {"uuid": UUIDS[0], "pci": "x"}, D1: {"uuid": UUIDS[1], "pci": "y"}}
    bad(book, clock, P0)
    book.observe(P0, "driver", True)
    book.observe(P1, "xid", False, "xid", "Xid 120", sure=True, hard=True)
    for _ in range(40):
        clock.t += 15
        w.once()
        settle(w)
    assert [u for _a, u in seen] == [UUIDS[0]]
    assert book.out(P0) is None and book.state(P1) == "fenced"


def test_a_proof_is_only_run_on_a_card_nobody_can_be_given(book, clock):
    seen, holder = [], {}
    w = fd.FaultWatch(book, [], popen=fake_popen('{"ok": false, "detail": "wrong result after 61 s"}\n', seen), busy=holder.get)
    book.cards = {D0: {"uuid": UUIDS[0], "pci": "x"}}
    with pytest.raises(Refused, match="in service"):
        w.prove(P0, 10, "me")
    book.act(P0, "repair", "me", "checking it")
    holder[D0] = "training"
    with pytest.raises(Refused, match="in use by training"):
        w.prove(P0, 10, "me")
    holder.clear()
    with pytest.raises(Refused, match="5 to 120"):
        w.prove(P0, 0.5, "me")
    w.prove(P0, 10, "me")
    settle(w)
    assert "600" in seen[0][0] and book.parts[P0]["evidence"]["proof"]["hard"]
    with pytest.raises(Refused, match="hard fault"):
        book.act(P0, "return", "me", "whatever")


def test_a_detector_that_raises_stops_nothing(book, clock):
    class Broken:
        every_s = 0

        def check(self):
            raise RuntimeError("boom")
    log = []
    w = fd.FaultWatch(book, [Broken()], log=log.append)
    w.once(); w.once()
    assert len(log) == 2 and "boom" in log[0]


def test_the_small_proof_waits_for_a_lease_and_is_tried_again_when_it_could_not_run(book, clock):
    seen, holder = [], {D0: "training"}
    w = fd.FaultWatch(book, [], popen=fake_popen('{"ok": null, "detail": "OutOfMemoryError"}\n', seen), busy=holder.get)
    book.cards = {D0: {"uuid": UUIDS[0], "pci": "x"}}
    bad(book, clock, P0)
    book.observe(P0, "driver", True)

    def turns(n):
        for _ in range(n):
            clock.t += 100
            w.once()
            settle(w)
    turns(10)
    assert not seen
    holder.clear()
    turns(10)
    assert len(seen) == 2 and "OutOfMemoryError" in book.out(P0)


# -- how a fault ends -----------------------------------------------------------------
GB = 2 ** 30


def disk_watch(book, clock, tmp_path, free):
    """A watch over a simulated disk of ``free["gb"]``; all clocks are the test's."""
    d = fd.DiskDetector(book, "box", str(tmp_path), run=lambda *_: (0, "", ""), usage=lambda _p: type("U", (), {"free": free["gb"] * GB}))
    return fd.FaultWatch(book, [d], clock=clock)


def seconds_until(watch, clock, done, limit=600):
    for s in range(limit):
        if done():
            return s
        clock.t += 1
        watch.once()
    raise AssertionError("it never happened")


def test_every_kind_a_detector_reports_says_how_it_ends():
    source = open(fd.__file__).read() + open(faults.__file__).read()
    for kind in __import__("re").findall(r'"((?:driver|broker|card|reset|disk|jobs|not)-[a-z-]+|unreachable|memory|disk|xid|wrong-result|proof-failed)"', source):
        if kind not in ("disk-cleanup", "driver-", "broker-"):
            assert kind in faults.RULES, kind


def test_a_cleaned_disk_returns_in_seconds_without_anyone_telling(book, clock, tmp_path):
    free = {"gb": 50}
    w = disk_watch(book, clock, tmp_path, free)
    w.once()
    free["gb"] = 0.5
    assert seconds_until(w, clock, lambda: book.out("host:box")) <= 45       # both directions
    assert "needs 4.5 GiB more free" in book.out("host:box")
    row = book.view()[0]
    assert clock.t - row["read_at"] <= 5 and 0 < row["next_read_at"] - clock.t <= 5
    free["gb"] = 3                          # cleaned a little: over the fencing mark, under the return mark
    for _ in range(60):
        clock.t += 1; w.once()
    assert "needs 2.0 GiB more free" in book.out("host:box")
    free["gb"] = 6
    assert seconds_until(w, clock, lambda: not book.out("host:box")) <= 9


def test_a_disk_that_fills_again_at_once_is_not_let_back_and_never_needs_a_person(book, clock, tmp_path):
    free = {"gb": 0.5}
    w = disk_watch(book, clock, tmp_path, free)
    seconds_until(w, clock, lambda: book.out("host:box"))
    free["gb"] = 6
    seconds_until(w, clock, lambda: book.state("host:box") == "proving")
    free["gb"] = 0.5
    for _ in range(30):
        clock.t += 1; w.once()
        assert book.out("host:box")
    for _ in range(7):                      # seven times in a day, and still a matter of seconds
        free["gb"] = 6
        assert seconds_until(w, clock, lambda: not book.out("host:box")) <= 9
        free["gb"] = 0.5
        seconds_until(w, clock, lambda: book.out("host:box"))


def test_a_restart_reads_again_what_was_out_and_finds_it_healed(tmp_path, clock):
    path, free = str(tmp_path / "f.json"), {"gb": 0.5}
    book = FaultBook(path, clock=clock, host="box")
    seconds_until(disk_watch(book, clock, tmp_path, free), clock, lambda: book.out("host:box"))
    for healed in (False, True):
        free["gb"] = 6 if healed else 0.5
        clock.t += 7200                     # down for two hours
        again = FaultBook(path, clock=clock, host="box")
        w = disk_watch(again, clock, tmp_path, free)
        assert again.state("host:box") == "unknown" and "being read again" in again.out("host:box")
        w.once()
        assert again.state("host:box") == ("proving" if healed else "fenced")
        if healed:
            assert seconds_until(w, clock, lambda: not again.out("host:box")) <= 4


def test_evidence_nobody_reads_again_becomes_unknown_and_a_persons_word_does_not(book, clock):
    bad(book, clock, P0)
    book.act("host:far", "retire", "me", "sold")
    book.observe(P1, "xid", False, "xid", "Xid 120", sure=True, hard=True)
    clock.t += 3600
    assert book.state(P0) == "unknown" and "unknown: last read" in book.out(P0) and book.comes_back(P0)
    assert book.state("host:far") == "retired" and book.state(P1) == "fenced"
    assert "waits for a person" in book.out(P1)
    book.observe(P0, "driver", False, "driver-hung", "no answer")
    assert book.state(P0) == "fenced"


def test_a_card_that_nothing_reads_any_more_takes_no_work(book, clock):
    book.cards = {D0: {"uuid": UUIDS[0], "pci": "x"}}
    g = fd.GpuDetector(book, "box", run=smi({UUIDS[0]: "None"}), clock=clock)
    w = fd.FaultWatch(book, [g], clock=clock)
    w.once()
    check, g.check = g.check, lambda: (_ for _ in ()).throw(RuntimeError("stuck"))
    assert 60 < seconds_until(w, clock, lambda: book.out(P0)) < 120
    assert "nothing has read this card" in book.out(P0)
    g.check = check
    assert seconds_until(w, clock, lambda: not book.out(P0)) <= 15


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setitem(faults.RULES, "disk", faults.RULES["disk"]._replace(steady_s=0.05))
    monkeypatch.setattr(fd.FaultWatch, "GAP_S", 0.3)


def test_recheck_answers_with_the_new_state_or_what_is_missing(tmp_path, quick):
    book, free = FaultBook(host="box"), {"gb": 0.5}
    w = disk_watch(book, time.monotonic, tmp_path, free)
    book.observe("host:box", "disk", False, "disk", "0.5 GiB free", sure=True)
    free["gb"] = 2
    assert "needs 3.0 GiB more free" in w.recheck("host:box")[0]["out"]
    free["gb"] = 6
    began = time.monotonic()
    assert w.recheck("host:box")[0]["state"] == "healthy" and time.monotonic() - began < 2
    assert w.recheck() == []


def test_recheck_never_heals_what_waits_for_a_person(book, clock, monkeypatch):
    monkeypatch.setattr(fd.FaultWatch, "GAP_S", 0.0)
    book.cards = {D0: {"uuid": UUIDS[0], "pci": "x"}}
    w = fd.FaultWatch(book, [fd.GpuDetector(book, "box", run=smi({UUIDS[0]: "None"}), clock=clock)], clock=clock)
    book.observe(P0, "xid", False, "xid", "Xid 120", sure=True, hard=True)
    book.act("host:box", "retire", "me", "sold")
    for _ in range(5):
        clock.t += 5
        rows = {r["part"]: r for r in w.recheck()}
    assert "waits for a person" in rows[P0]["out"] and rows["host:box"]["state"] == "retired"
    assert rows[P0]["next_read_at"] is None


def test_rechecks_that_come_together_are_one_measurement(tmp_path, quick):
    book, looks = FaultBook(host="box"), []
    d = fd.DiskDetector(book, "box", str(tmp_path), run=lambda *_: looks.append(time.monotonic()) or (0, "", ""),
                        usage=lambda _p: type("U", (), {"free": 9 * GB}))
    w, refused = fd.FaultWatch(book, [d]), []

    def ask():
        try:
            w.recheck()
        except Refused as e:
            refused.append(str(e))
    threads = [threading.Thread(target=ask) for _ in range(20)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert len(looks) <= 3 and len(refused) >= 1
    ask(); ask()
    assert min(b - a for a, b in zip(looks, looks[1:])) >= 0.28


def test_a_restarted_service_is_tried_at_once(book, clock):
    part, began = f"service:{D0}/llm", {}
    o = fd.Outcomes(book, clock, other_copy=lambda *_: True, started=lambda p: began.get(p, 0.0))
    w = fd.FaultWatch(book, [o], clock=clock)
    for _ in range(3):
        o.add("load:llm", part, False, "HTTP 500")
    w.once()
    assert "a restart of that service, or" in book.out(part)
    clock.t += 10
    began[part] = clock.t
    assert seconds_until(w, clock, lambda: not book.out(part)) <= 12


def test_failures_forgotten_in_a_restart_do_not_keep_a_card_out_for_ever(tmp_path, clock):
    path, part = str(tmp_path / "f.json"), f"service:{D0}/llm"
    FaultBook(path, clock=clock).observe(part, "outcomes", False, "jobs-fail-here", "3 failures", sure=True)
    book = FaultBook(path, clock=clock)
    w = fd.FaultWatch(book, [fd.Outcomes(book, clock)], clock=clock)
    assert book.out(part)
    assert seconds_until(w, clock, lambda: not book.out(part)) <= 10


def test_one_answer_of_a_host_is_one_reading(book, clock):
    reach = {"b": {"how": "ok", "at": 1}, "c": {"how": "refused", "at": 1}}
    w = fd.HostDetector(book, lambda: ["b", "c"], lambda: reach, lambda: {})
    for _ in range(20):
        w.check()
        clock.t += 15
    assert not book.out("service:c/harmony-broker")
    w.hosts = lambda: ["b"]                 # c was taken off the fleet list
    w.check()
    assert book.state("service:c/harmony-broker") == "healthy"


# -- cards that were changed while the machine was off ------------------------
class Cards:
    def __init__(self, state, *uuids):
        self.state, self.cards = state, {fd.device_suffix(u): u for u in uuids}

    def refuses(self, device):
        return None


def started(tmp_path, monkeypatch, known, local, answers):
    """hostd's detector after a start with ``local`` cards and a record that knows ``known``."""
    from livestack_node import hostd
    from livestack_node.hostbroker import HostBroker
    monkeypatch.setattr(hostd, "_machine_name", lambda: "box")
    monkeypatch.setattr(fd.FaultWatch, "start", lambda self: None)
    path = tmp_path / "faults.json"
    first = FaultBook(str(path), host="box", boot_id="boot-1")
    for u in known:
        first.cards[f"box/{fd.device_suffix(u)}"] = {"uuid": u, "pci": "0000:01:00"}
        first.observe(f"device:box/{fd.device_suffix(u)}", "driver", False, "card-gone", "gone", hard=True)
    first.save()
    b = HostBroker(devices=[], peers=[])
    b.host_id, b.local_gpus = "box", local
    watch = hostd.watch_faults(b, path=str(path), log=lambda *_: None)
    gpu = next(d for d in watch.detectors if isinstance(d, fd.GpuDetector))
    gpu.run = smi(answers)
    gpu.check()
    return b.faults, gpu


def test_a_replacement_card_is_watched_although_the_old_one_is_out(tmp_path, monkeypatch):
    book, gpu = started(tmp_path, monkeypatch, [UUIDS[0]], Cards("ok", UUIDS[1]), {UUIDS[1]: "None"})
    assert list(book.cards) == [D1] and P0 in book.parts      # the old card's record is kept


def test_a_machine_without_a_card_does_not_ask_the_driver(tmp_path, monkeypatch):
    book, gpu = started(tmp_path, monkeypatch, UUIDS, Cards("none"), {})
    assert book.cards == {} and gpu.run.asked == []


def test_an_unreadable_driver_forgets_no_card(tmp_path, monkeypatch):
    book, gpu = started(tmp_path, monkeypatch, [UUIDS[0]], Cards("unreadable"), {UUIDS[0]: None})
    assert list(book.cards) == [D0]
