"""CPU work is placed by need too: RAM and cores are claimed on a host the caller never names."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from livestack_node import host_run
from livestack_node.gpu_need import GIB, validate
from livestack_node.host_hold import refusal
from livestack_node.host_ledger import HostLedger

RUNNER = {"python": "/py", "pythonpath": "/rel"}
NEED = validate({"ram_gib": 20, "cpus": 8, "paths": ["~/repo"]}, gpu=False)


def report(host, ram=90, cpus=32, **over):
    return ({"hosts": {host: {"ram_bytes": ram * GIB}}},
            {"os": "linux", "arch": "x86_64", "cpus": cpus, "disk_free_bytes": 400 * GIB, "paths": {"~/repo": True}, "runner": RUNNER, **over})


def test_the_emptiest_host_that_fits_comes_first_and_the_rest_say_why():
    rows = host_run.rank_hosts(NEED, {"small": report("small", cpus=6), "mid": report("mid", 49, 16), "big": report("big"),
                                      "full": report("full", ram=3), "bare": report("bare", paths={"~/repo": False}), "gone": "its broker did not answer: x"})
    assert [r["host"] for r in rows if r["fits"]] == ["big", "mid"]
    why = {r["host"]: r["why_not"] for r in rows if not r["fits"]}
    assert "6.0 cpus" in why["small"] and "3.0 ram_gib" in why["full"] and "not there" in why["bare"] and "answer" in why["gone"]


def test_a_host_run_names_no_vram():
    with pytest.raises(ValueError):
        validate({"vram_gib": 1, "ram_gib": 1}, gpu=False)


def test_room_counts_claims_that_have_not_been_used_yet():
    free = dict(available=40 * GIB, outstanding=0, cores=32, load=1.0, held_cpus=0)
    assert refusal(20, 8, **free) is None
    assert "RAM" in refusal(20, 8, **{**free, "outstanding": 18 * GIB})
    assert "cores" in refusal(20, 8, **{**free, "held_cpus": 26})
    assert "cores" in refusal(20, 8, **{**free, "load": 30.0})


def test_a_refused_host_is_passed_over_for_the_next():
    asked = []

    def attempter(choice, base, **job):
        asked.append((choice["host"], base))
        return (choice["host"] == "b", 0 if choice["host"] == "b" else 75)

    rows = [{"host": "a", "fits": True}, {"host": "b", "fits": True}]
    assert host_run.run(NEED, {"a": "http://a", "b": "http://b"}, wait_seconds=0, planner=lambda *_: rows, attempter=attempter) == 0
    assert asked == [("a", "http://a"), ("b", "http://b")]


def test_the_caller_moves_its_data_once_the_host_is_known():
    did = []
    rows = [{"host": "a", "fits": True}, {"host": "b", "fits": True}]
    status = host_run.run(NEED, {"a": "http://a", "b": "http://b"}, wait_seconds=0, planner=lambda *_: rows, before="push", after="fetch",
                          here=lambda c, h, b: did.append((c, h)) or (c == "push" and h == "a"),
                          attempter=lambda choice, base, **_: did.append(("run", choice["host"])) or (True, 3))
    assert status == 3 and did == [("push", "a"), ("push", "b"), ("run", "b"), ("fetch", "b")]


def hold(tmp_path, *command, **popen):
    root = Path(host_run.__file__).parents[1]
    return subprocess.Popen([sys.executable, "-m", "livestack_node.host_hold", "--attempt", "a" * 32, "--owner", "t", "--ram-gib", "0.01",
                             "--cpus", "0.01", "--max-seconds", "30", "--marker", "GO", "--", *command], cwd=root, stdin=subprocess.PIPE,
                            stderr=subprocess.PIPE, env={**os.environ, "LIVESTACK_HOST_LEDGER_DIR": str(tmp_path), "PYTHONPATH": str(root)}, **popen)


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
def test_the_claim_lives_as_long_as_the_program_and_the_connection(tmp_path, monkeypatch):
    p = hold(tmp_path, "sleep", "20")
    line = p.stderr.readline()
    if b"needs" in line:
        pytest.skip("this machine has no room now")
    assert line.strip() == b"GO"
    assert [e["owner"] for e in HostLedger(tmp_path).entries("attempt")] == ["t"]
    p.stdin.close()                       # the caller is gone
    assert p.wait(15) == 128 + 15
    assert HostLedger(tmp_path).entries("attempt") == []
