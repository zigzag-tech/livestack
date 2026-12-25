"""A node's capability is probed once at a time, at the broker and in the facade
(2026-12-03, xc-tower-ubuntu: a slow node's capability asked the broker's /fleet, every
/fleet probed that node again, and all 40 broker worker threads waited on it)."""
import threading
import time

from livestack_node.hostbroker import HostBroker
from livestack_node.planner import Device


def test_concurrent_fleet_views_probe_a_slow_node_once():
    b = HostBroker([Device("g0", "h", capacity={"vram_bytes": 1}, reserved={"vram_bytes": 0})], [])
    calls = []
    release = threading.Event()

    class Slow:
        def capability(self):
            calls.append(1)
            release.wait(5)
            return {"ready": True}
    b._capabilities["n"] = {"ready": False}          # what was last known
    peer = Slow()
    results = []
    threads = [threading.Thread(target=lambda: results.append(b._capability_of(peer, "n", 100.0)))
               for _ in range(10)]
    for t in threads:
        t.start()
    time.sleep(0.2)
    assert len(calls) == 1                           # one probe; nine got the last known
    release.set()
    for t in threads:
        t.join(5)
    assert results.count({"ready": False}) == 9 and {"ready": True} in results
