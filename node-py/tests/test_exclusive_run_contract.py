"""The contract zz-tower0's histo training holds the exclusive runner to, against main's real
host broker (the owner's statement, 2026-12-03):

1. launcher: `python -m livestack_node.fenced_exclusive_run --device-id <card> --owner <who>
   --min-free-gib <n> --max-seconds <n> -- <cmd>`; the child's return code is the exit status;
2. journal: exactly one JSON line per launch with state "exclusive", the device_id, an int
   child_pid and a non-empty string lease_id;
3. status: GET /status lists the lease under device_leases while the child runs;
4. release: that lease_id is gone from /status after the child exits.
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
uvicorn = pytest.importorskip("uvicorn")

from livestack_node.hostbroker import HostBroker  # noqa: E402
from livestack_node.hostd import build_app  # noqa: E402
from livestack_node.planner import Device  # noqa: E402

from test_exclusive_http import _Peer  # noqa: E402

NODE_PY = Path(__file__).resolve().parents[1]
DEVICE = "zz-tower0/047c916a"


@pytest.fixture
def broker_url(tmp_path, monkeypatch):
    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path / "ledger"))
    peer = _Peer("http://isolated-peer", "alpha", resident=False)
    peer.device_id = DEVICE
    peer.device_memory = lambda: {"vram_bytes": 25 * 2**30}
    peer.device_capacity = lambda: {"vram_bytes": 25 * 2**30}
    broker = HostBroker([Device(DEVICE, "zz-tower0", capacity={"vram_bytes": 25 * 2**30},
                                reserved={"vram_bytes": 0})], [peer], clock=time.monotonic)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(build_app(broker), log_level="error", lifespan="off"))
    threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True).start()
    deadline = time.monotonic() + 5
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.started
    yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    server.should_exit = True


def status(url):
    with urllib.request.urlopen(url + "/status", timeout=10) as r:
        return json.loads(r.read())


def launch(url, tmp_path, child, exit_code_file=None):
    env = {**os.environ, "PYTHONPATH": str(NODE_PY),
           "HARMONY_WARM_FENCE_DIR": str(tmp_path / "fences")}
    return subprocess.Popen(
        [sys.executable, "-m", "livestack_node.fenced_exclusive_run", "--device-id", DEVICE,
         "--owner", "histo-reader", "--min-free-gib", "22", "--max-seconds", "60",
         "--broker", url, "--", sys.executable, "-c", child],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def test_the_launcher_journal_status_and_release_contract(broker_url, tmp_path):
    marker = tmp_path / "running"
    go = tmp_path / "go"
    child = (f"import os,time,pathlib;pathlib.Path({str(marker)!r}).write_text(os.environ['HARMONY_DEVICE_LEASE_ID'])\n"
             f"while not pathlib.Path({str(go)!r}).exists(): time.sleep(.05)\nraise SystemExit(7)")
    proc = launch(broker_url, tmp_path, child)
    deadline = time.monotonic() + 30
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert marker.exists(), proc.stderr.read() if proc.poll() is not None else "child never started"
    lease_id = marker.read_text()
    # 3. while the child runs, /status lists its lease
    assert [l["lease_id"] for l in status(broker_url)["device_leases"]] == [lease_id]
    go.write_text("")
    out, err = proc.communicate(timeout=30)
    # 1. the child's return code is the exit status
    assert proc.returncode == 7, err
    # 2. exactly one JSON journal line, with the fields the owner reads
    lines = [json.loads(l) for l in (out + err).splitlines() if l.startswith("{")]
    assert len(lines) == 1
    j = lines[0]
    assert j["state"] == "exclusive" and j["device_id"] == DEVICE
    assert isinstance(j["child_pid"], int) and isinstance(j["lease_id"], str) and j["lease_id"] == lease_id
    assert not Path(f"/proc/{j['child_pid']}").exists()
    # 4. the lease is gone after the child exits
    assert all(l["lease_id"] != lease_id for l in status(broker_url)["device_leases"])
