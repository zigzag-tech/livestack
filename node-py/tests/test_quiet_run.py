"""`gpu_run --share --quiet`: a failure counts only from a card whose neighbours were quiet."""
import io
import json
import os
import signal
import subprocess
import sys
import time

import pytest

from livestack_node import gpu_run, quiet_card
from livestack_node.quiet_card import Watch, Whose

MB = {"runner": {"python": sys.executable, "pythonpath": os.getcwd()}, "cuda_visible": "GPU-none"}


def said(verdict, exit=0, **more):
    return {"verdict": verdict, "exit": exit, "stopped": False, "neighbours_worst": 80.0, "neighbours": ["flux"], **more}


STOPPED = said("disturbed", exit=None, stopped=True)
BUSY = {"verdict": "busy", "neighbours_mean": 70.0, "neighbours": ["flux"]}


def drive(capfd, runs, *, devices=("a/0", "b/0"), whole=("w/0",), wait=3600, passes=lambda text: text != b"bad"):
    """`runs`: per attempt (report, output, seconds). Returns status, what was asked for, stdout, the verdict line."""
    now, tried, left = [0.0], [], list(runs)

    def planner(*_, share):
        rows = [{"device": d, "fits": True, "evicts": [], "share": True} for d in devices] if share else [
            {"device": d, "fits": True, "evicts": []} for d in whole]
        return {"ranked": rows or [{"device": "x/0", "fits": False, "waits": True, "why_not": "leased by x"}], "asked": "http://b"}

    def attempter(choice, broker, *, stdout, report, quiet, **job):
        tried.append((choice["device"], quiet["stop"], now[0]))
        told, text, seconds = left.pop(0)
        report.update(told)
        stdout.write(text)
        now[0] += seconds
        if told.get("verdict") == "busy" or told == {}:
            return False, 75
        return True, 75 if told["stopped"] else told["exit"]
    out = io.BytesIO()
    status = gpu_run.run_quiet("http://b", "qa", {"vram_gib": 3}, quiet={"limit": 20, "patience": 20}, wait_seconds=wait,
                               planner=planner, attempter=attempter, judge=lambda _c, f: f.seek(0) == 0 and passes(f.read()), out=out,
                               clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))
    line = json.loads(capfd.readouterr().err.strip().splitlines()[-1])
    assert line["state"] == "quiet-verdict" and line["status"] == status
    return status, tried, out.getvalue(), line


def test_a_card_busy_before_the_start_is_left_for_the_next(capfd):
    status, tried, out, line = drive(capfd, [(BUSY, b"", 6), (said("quiet"), b"good", 60)])
    assert (status, [t[0] for t in tried], out, line["verdict"]) == (0, ["a/0", "b/0"], b"good", "quiet")
    assert line["attempts"][0] == {"device": "a/0", "verdict": "busy", "neighbours_mean": 70.0, "neighbours": ["flux"]}


def test_a_run_disturbed_midway_moves_on_and_its_output_is_dropped(capfd):
    status, tried, out, line = drive(capfd, [(STOPPED, b"half", 40), (said("quiet"), b"good", 60)])
    assert (status, [t[0] for t in tried], out, line["verdict"]) == (0, ["a/0", "b/0"], b"good", "quiet")
    assert line["attempts"][0]["stopped"]


@pytest.mark.parametrize("report,text,status", [(said("quiet", exit=3), b"why", 3), (said("quiet"), b"bad", 0)])
def test_a_failure_on_a_quiet_card_is_the_programs_own(capfd, report, text, status):
    got, tried, out, line = drive(capfd, [(report, text, 60)])
    assert (got, len(tried), out, line["verdict"], line["passed"]) == (status, 1, text, "quiet", False)


def test_a_disturbed_run_that_passes_counts(capfd):
    status, tried, out, line = drive(capfd, [(said("disturbed"), b"good", 60)])
    assert (status, len(tried), out, line["verdict"], line["passed"]) == (0, 1, b"good", "disturbed", True)


def test_a_failure_beside_unknown_load_is_tried_elsewhere_and_a_pass_is_never_called_quiet(capfd):
    status, tried, out, line = drive(capfd, [(said("unknown"), b"bad", 60), (said("unknown"), b"good", 60)])
    assert (status, [t[0] for t in tried], out, line["verdict"]) == (0, ["a/0", "b/0"], b"good", "unknown")


def test_a_disturbing_card_is_avoided_and_allowed_again_later(capfd):
    _, tried, _, _ = drive(capfd, [(STOPPED, b"", 40), (said("quiet"), b"good", 60)], devices=("a/0",))
    assert [t[0] for t in tried] == ["a/0", "a/0"] and tried[1][2] >= 40 + gpu_run.AVOID_S


def test_a_whole_card_comes_last_and_is_not_stopped(capfd):
    status, tried, out, line = drive(capfd, [(STOPPED, b"", 40)] * 3 + [(said("quiet"), b"bad", 60)], devices=("a/0", "b/0", "c/0"))
    assert [t[:2] for t in tried] == [("a/0", True), ("b/0", True), ("c/0", True), ("w/0", False)]
    assert (status, out, line["verdict"], line["whole"]) == (0, b"bad", "quiet", True)


def test_cards_that_stay_busy_lead_to_a_whole_card_after_half_the_wait(capfd):
    _, tried, _, line = drive(capfd, [(BUSY, b"", 6)] * 3 + [(said("quiet"), b"good", 60)], devices=("a/0",), wait=600)
    assert tried[-1][0] == "w/0" and tried[-1][2] >= 300 and all(t[0] == "a/0" for t in tried[:-1])


def test_nothing_ran_says_so_and_a_disturbed_result_is_still_handed_over(capfd):
    status, _, out, line = drive(capfd, [(BUSY, b"", 6)] * 9, devices=("a/0",), whole=(), wait=300)
    assert (status, out, line["verdict"]) == (75, b"", "not-run")
    status, _, out, line = drive(capfd, [(said("disturbed", exit=4), b"slow", 60)] + [(STOPPED, b"", 30)] * 2, devices=("a/0", "b/0", "c/0"),
                                 whole=(), wait=300)
    assert (status, out, line["verdict"], line["passed"]) == (4, b"slow", "disturbed", False)


# What the monitor says of a card.

def watched(loads, limit=20, patience=20, whose=lambda pid: pid == 1):
    """`loads`: per second {pid: percent}, or None where the driver says nothing. Process 1 is ours."""
    whose = type("W", (), {"names": {2: "flux"}, "__call__": lambda _self, pid: whose_of(pid)})() if (whose_of := whose) else None
    watch, stopped = Watch(limit, patience), None
    for t, load in enumerate(loads):
        watch.add(t, t + 1, 99, load, whose)
        if stopped is None and watch.over():
            stopped = t + 1
    return watch.report(0), stopped


def test_our_own_load_is_not_a_neighbours():
    report, stopped = watched([{1: 95, 2: 3}] * 60)
    assert (report["verdict"], report["neighbours_mean"], stopped) == ("quiet", 3.0, None)


def test_a_lasting_neighbour_stops_the_run_and_a_short_one_only_marks_it():
    report, stopped = watched([{1: 90}] * 30 + [{1: 40, 2: 50}] * 30)
    assert report["verdict"] == "disturbed" and 35 <= stopped <= 50 and report["neighbours"] == ["flux"]
    report, stopped = watched([{1: 90}] * 30 + [{1: 40, 2: 50}] * 6 + [{1: 90}] * 30)
    assert (report["verdict"], stopped) == ("disturbed", None) and report["disturbed_s"][0][0] in range(25, 32)
    assert watched([{1: 90}] * 30 + [{2: 60}] + [{1: 90}] * 30)[0]["verdict"] == "quiet"      # one second passes unseen


@pytest.mark.parametrize("loads,whose", [([None] * 60, lambda pid: False), ([{}] * 60, lambda pid: False),   # a busy card nobody is named for
                                         ([{1: 50, 7: 40}] * 60, lambda pid: True if pid == 1 else None), ([], lambda pid: False),
                                         ([{1: 90}] * 30 + [None] * 30, lambda pid: True)])
def test_what_is_not_measured_is_unknown_never_quiet(loads, whose):
    report, stopped = watched(loads, whose=whose)
    assert (report["verdict"], stopped) == ("unknown", None)


def test_the_card_before_the_start_and_one_without_process_figures():
    clock = iter(range(1000))
    look = lambda reading: quiet_card.before(lambda: reading, Whose(0, "t", gone=False), 20, 5, clock=lambda: next(clock), sleep=lambda _s: None)
    assert look((90, {os.getpid(): 60}))["verdict"] == "busy"
    assert look((90, None))["verdict"] == "busy"         # nothing of ours runs yet: the card's own figure will do
    assert look((3, {}))["verdict"] == "quiet"
    assert look((None, None))["verdict"] == "unknown"


def test_a_process_is_ours_by_its_parents_or_its_environment():
    tree = subprocess.Popen(["sh", "-c", "sleep 30 & echo $!; wait"], stdout=subprocess.PIPE, text=True)
    lost = subprocess.run(["sh", "-c", "setsid sleep 30 >/dev/null 2>&1 & echo $!"], capture_output=True, text=True,
                          env={**os.environ, quiet_card.MARK: "mine"})
    grandchild, orphan = int(tree.stdout.readline()), int(lost.stdout)
    try:
        time.sleep(.2)
        assert [Whose(tree.pid, "mine")(p) for p in (grandchild, orphan, os.getpid(), 2 ** 30)] == [True, True, False, None]
        assert Whose(tree.pid, "other")(orphan) is False
    finally:
        for pid in (grandchild, orphan):
            os.kill(pid, signal.SIGKILL)
        tree.wait()


def inner(monkeypatch, command, **quiet):
    """The very shell text the lease would run, taken from remote_script."""
    joined, join = [], gpu_run.shlex.join
    monkeypatch.setattr(gpu_run.shlex, "join", lambda words: joined.append(list(words)) or join(words))
    gpu_run.remote_script({"device": "a/0", "share": True, **MB}, "u", owner="qa", vram_gib=3, workdir="~/", max_seconds=60,
                          marker="harmony-gpu-started-u", command=command, quiet={"limit": 20, "patience": 20, "stop": True, **quiet})
    monkeypatch.undo()
    return joined[-1][-1]


def test_the_monitor_travels_with_the_job_and_says_unknown_without_a_card(monkeypatch):
    done = subprocess.run(["/bin/sh", "-c", inner(monkeypatch, ["sh", "-c", "echo out; exit 7"])], capture_output=True, text=True,
                          env={**os.environ, "CUDA_VISIBLE_DEVICES": "GPU-none", "PYTHONPATH": "/nowhere"}, cwd="/")
    lines = [l for l in done.stderr.splitlines() if l.startswith("harmony-gpu-quiet-u ")]
    before, after = (json.loads(l.split(" ", 1)[1]) for l in lines)
    assert (done.returncode, done.stdout) == (7, "out\n")
    assert (before["verdict"], after["verdict"], after["exit"], after["stopped"]) == ("unknown", "unknown", 7, False)


def test_a_disturbed_program_is_told_to_stop_and_may_tidy_up(tmp_path):
    code = ("import os,sys,signal\nfrom livestack_node import quiet_card as q\nos.setsid()\nq.STEP_S=.05\n"
            "w=q.Watch(20,.5)\nr=q.supervise(['sh','-c','trap \"echo tidy > %s; exit\" TERM; while :; do sleep .1; done'],"
            "lambda:(99,{1:80}),w,stop=True,tag='t')\nprint(__import__('json').dumps(r))" % (tmp_path / "tidy"))
    done = subprocess.run([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, timeout=20)
    report = json.loads(done.stdout)
    assert report["stopped"] and report["verdict"] == "disturbed" and report["exit"] is None and not report["interrupted"] and (tmp_path / "tidy").exists()


def test_the_report_is_taken_out_of_the_programs_output(monkeypatch, capfdbinary):
    text = ("import sys;e=sys.stderr;e.write('harmony-gpu-started-U\\n');e.write('open line');"
            "e.write('harmony-gpu-quiet-U {\"verdict\": \"quiet\", \"exit\": 0}\\n');"
            "e.write('{\"state\": \"shared-ended\", \"beside_busy\": [\"llm\"]}\\n');print('result')")
    monkeypatch.setattr(gpu_run, "remote_script", lambda choice, unit, marker, **_: marker)
    monkeypatch.setattr(gpu_run, "_argv", lambda _a, script: [sys.executable, "-c", text.replace("U", script.removeprefix("harmony-gpu-started-"))]
                        if script.startswith("harmony") else ["false"])
    report = {}
    with open(os.devnull, "wb") as out:
        assert gpu_run.attempt({"broker": "http://127.0.0.1:1"}, "", stdout=out, report=report) == (True, 0)
    assert report == {"verdict": "quiet", "exit": 0, "models": ["llm"]}
    shown = capfdbinary.readouterr().err
    assert b"open line\n" in shown and b"harmony-gpu-quiet" not in shown


def test_the_output_is_judged_here(tmp_path):
    with open(tmp_path / "o", "w+b") as f:
        f.write(b"fine\n")
        assert gpu_run.judged("grep -q fine", f) and not gpu_run.judged("grep -q bad", f) and gpu_run.judged(None, f)
