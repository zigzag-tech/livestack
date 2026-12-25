"""Every broker links every other one from one shared fleet list, and a linked broker it
cannot see through is a NAMED gap in each fleet view (2026-12-03: xc-tower-ubuntu's stale
LIVESTACK_LINK_PEERS hid zz-whitby and zz-leaky from a 5.6 h placement dry run)."""
import os
import time

import pytest

pytest.importorskip("fastapi")

from livestack_node import hostd  # noqa: E402
from livestack_node.hostbroker import HostBroker  # noqa: E402
from livestack_node.planner import Device  # noqa: E402


def _broker(host):
    b = HostBroker([Device(f"{host}/gpu0", host, capacity={"vram_bytes": 24 * 2**30},
                           reserved={"vram_bytes": 0})], [], clock=time.monotonic)
    b.host_id = host
    return b


def test_one_fleet_list_links_every_other_broker_and_follows_edits(tmp_path, monkeypatch):
    fleet = tmp_path / "fleet-brokers"
    fleet.write_text("# the fleet\nxc-tower-ubuntu=http://100.64.0.18:8799\n"
                     "zz-whitby=http://100.64.0.27:8799/\n")
    monkeypatch.setenv("LIVESTACK_FLEET_BROKERS_FILE", str(fleet))
    b = _broker("xc-tower-ubuntu")
    b.link_peers = ["zz-tower0=http://100.64.0.3:8799", "zz-whitby=http://100.64.0.27:8799"]
    assert b.link_peers == ["zz-tower0=http://100.64.0.3:8799", "zz-whitby=http://100.64.0.27:8799"]
    fleet.write_text(fleet.read_text() + "zz-leaky=http://100.64.0.8:8799  # 4080 32 GB\n")
    os.utime(fleet, (time.time() + 5, time.time() + 5))
    assert b.link_peers[-1] == "zz-leaky=http://100.64.0.8:8799"


def test_an_old_build_and_a_dead_host_are_named_gaps(tmp_path, monkeypatch):
    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path / "ledger"))
    monkeypatch.setenv("LIVESTACK_FLEET_BROKERS_FILE", str(tmp_path / "none"))
    b = _broker("zz-leaky")
    b.link_peers = ["zz-tower0=http://old", "zz-gone=http://dead"]
    import urllib.error

    def fake(url, timeout=5):
        if url.startswith("http://old"):
            raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
        raise OSError("connection refused")
    monkeypatch.setattr(hostd, "_http_json", fake)
    app = hostd.build_app(b)
    from fastapi.testclient import TestClient
    c = TestClient(app)
    for path in ("/harmony/capacity?scope=fleet", "/harmony/units?scope=fleet"):
        gaps = {g["host"]: g["gap"] for g in c.get(path).json()["unreachable"]}
        assert gaps == {"zz-tower0": "old-build", "zz-gone": "unreachable"}, path
