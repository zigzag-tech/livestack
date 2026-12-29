"""A card is eligible for what it was seen to do. A path that exists proves nothing."""
import os
import subprocess
import sys
import time

import pytest

from livestack_node import capabilities, gpu_run
from livestack_node.gpu_need import rank, validate

from test_gpu_need import advert, card, facts


@pytest.fixture
def program(tmp_path, monkeypatch):
    monkeypatch.setenv("LIVESTACK_CAPABILITIES_FILE", str(tmp_path / "kept/capabilities.json"))
    path = tmp_path / "browser"
    path.write_text("one")
    return path


def test_a_result_is_kept_per_card_until_the_program_changes(program, tmp_path):
    count = ["sh", "-c", f"echo x >> {tmp_path}/runs"]
    assert capabilities.prove("webgl", "joe/f4", [str(program)], count)
    assert capabilities.prove("webgl", "joe/f4", [str(program)], count)
    assert (tmp_path / "runs").read_text() == "x\n"
    assert capabilities.known() == {"webgl": {"f4": "proved"}}         # and nothing about joe's other card
    program.write_text("another version")
    assert capabilities.known() == {}


def test_a_failure_excludes_the_card_for_an_hour(program):
    assert not capabilities.prove("webgl", "joe/f4", [str(program)], ["false"])
    assert capabilities.known() == {"webgl": {"f4": "failed"}}
    assert capabilities.known(now=time.time() + 3601) == {}


def test_a_snap_is_known_by_its_revision_not_its_launcher(tmp_path, monkeypatch):
    seen = {"/usr/bin/chromium": "/usr/bin/snap", "/snap/chromium/current": str(tmp_path)}
    monkeypatch.setattr(os.path, "realpath", lambda p: seen[p])
    assert capabilities._identity("/usr/bin/chromium")[0] == str(tmp_path)


def test_the_planner_prefers_proved_cards_and_never_takes_a_failed_or_silent_host():
    ads = [advert(h, card(f"{h}/0")) for h in ("anew", "bad", "good", "old")]
    known = {"good": facts(capabilities={"webgl": {"0": "proved"}}), "bad": facts(capabilities={"webgl": {"0": "failed"}}),
             "anew": facts(capabilities={"webgl": {"1": "proved"}}), "old": facts()}
    rows = rank(validate({"vram_gib": 3}), ads, known, "qa", capability="webgl")
    assert [(r["device"], r.get("prove", False)) for r in rows if r["fits"]] == [("good/0", False), ("anew/0", True)]
    why = {r["device"]: r["why_not"] for r in rows if not r["fits"]}
    assert "failed its webgl proof" in why["bad/0"] and "cannot report" in why["old/0"]


def test_a_broker_that_ignores_the_capability_is_not_believed(monkeypatch):
    monkeypatch.setattr(gpu_run, "_plan", lambda broker, owner, need, asks: {"ranked": [], "capability": broker})
    assert gpu_run.plan(["old", "webgl"], "qa", {}, capability="webgl")["asked"] == "webgl"
    with pytest.raises(ValueError, match="does not know capabilities"):
        gpu_run.plan(["old"], "qa", {}, capability="webgl")


@pytest.mark.parametrize("proof,ran,status", [("true", True, 0), ("exit 3", False, 75)])
def test_an_unproved_card_is_proved_before_the_job_starts(program, monkeypatch, proof, ran, status):
    choice = {"device": "a/0", "cuda_visible": "GPU-zero", "prove": True,
              "runner": {"python": sys.executable, "pythonpath": os.getcwd()}}
    joined = []
    join = gpu_run.shlex.join
    monkeypatch.setattr(gpu_run.shlex, "join", lambda words: joined.append(list(words)) or join(words))
    gpu_run.remote_script(choice, "u", owner="qa", vram_gib=3, workdir="~/", max_seconds=60, marker="STARTED",
                          command=["echo", "job"], proof={"capability": "webgl", "of": [str(program)], "command": proof})
    done = subprocess.run(["/bin/sh", "-c", joined[-1][-1]], capture_output=True, text=True,
                          env={**os.environ, "HARMONY_DEVICE_ID": "a/0", "PYTHONPATH": os.getcwd()})
    assert done.returncode == status and ("STARTED" in done.stderr, done.stdout == "job\n") == (ran, ran)
