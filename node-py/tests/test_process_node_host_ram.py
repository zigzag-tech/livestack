"""A process node reports its worker's measured host memory as the unit's
`ram_bytes` when the unit declares none, so the broker's host pool counts it.
xc-tower-ubuntu 2026-12-02: the FLUX worker (~24 GB host RAM, VRAM-only footprint)
was co-placed with flash_next's 37 GB pinned arena on a 62 GB host and paged 30 GB
to swap."""
import os
import subprocess
import sys

from livestack_node.process_node import with_host_ram, worker_host_bytes


def test_the_worker_tree_is_measured_children_included():
    alone = worker_host_bytes(os.getpid())
    assert alone > 0
    child = subprocess.Popen([sys.executable, "-c",
                              "x = bytearray(64 << 20); import time; time.sleep(30)"])
    try:
        import time
        for _ in range(50):
            if worker_host_bytes(os.getpid()) >= alone + (48 << 20):
                break
            time.sleep(0.1)
        assert worker_host_bytes(os.getpid()) >= alone + (48 << 20)
    finally:
        child.kill(); child.wait()
    assert worker_host_bytes(2 ** 22 + 12345) == 0            # no such process


def test_an_undeclared_host_ram_is_the_measured_peak_and_a_declared_one_wins():
    row = {"kind": "flux", "footprint": {"vram_bytes": 38_000_000_000}}
    with_host_ram(row, 24_000_000_000)
    assert row["footprint"] == {"vram_bytes": 38_000_000_000, "ram_bytes": 24_000_000_000}
    assert row["host_ram_source"] == "measured-resident"
    declared = {"kind": "x", "footprint": {"vram_bytes": 1, "ram_bytes": 5}}
    assert with_host_ram(declared, 24)["footprint"]["ram_bytes"] == 5
    legacy = with_host_ram({"kind": "y", "footprint": 7}, 9)
    assert legacy["footprint"] == {"vram_bytes": 7, "ram_bytes": 9}
    assert with_host_ram({"kind": "z", "footprint": {"vram_bytes": 1}}, 0)["footprint"] == {"vram_bytes": 1}


def test_resident_memory_counts_no_swap_and_pinned_is_kept_apart(tmp_path):
    from livestack_node.process_node import worker_host_memory
    cg = tmp_path / "cg"
    cg.mkdir()
    (cg / "memory.stat").write_text("anon 3000000000\nfile 60000000000\nshmem 1000000000\n")
    (cg / "memory.swap.current").write_text("41000000000\n")
    mem = worker_host_memory(0, cg)
    # page cache (file) is not a need, swap is reported apart, never counted resident
    assert mem["resident"] == 4_000_000_000 and mem["swap"] == 41_000_000_000
    assert set(worker_host_memory(os.getpid())) == {"resident", "swap", "pinned"}


def test_the_node_reports_this_hosts_ram_for_the_broker_host_pool(tmp_path):
    from livestack_node.process_node import system_host_memory
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       65536000 kB\nMemFree:  1 kB\nMemAvailable:   32768000 kB\n")
    assert system_host_memory(meminfo) == {"total_bytes": 65536000 * 1024,
                                           "available_bytes": 32768000 * 1024}
    assert system_host_memory(tmp_path / "absent") is None
    live = system_host_memory()
    assert live is None or live["available_bytes"] <= live["total_bytes"]


def test_a_loading_unit_reports_the_host_ram_its_worker_holds_so_far(tmp_path, monkeypatch):
    import asyncio
    from livestack_node import process_node as pn
    monkeypatch.setattr(pn, "worker_host_memory", lambda pid, cg=None: {"resident": 30, "swap": 0, "pinned": 0})
    node = pn.ProcessNode({"host_id": "h", "node_id": "n", "device_id": "h/g0", "kind": "imagegen",
                           "port": 1, "worker_port": 2, "argv": ["x"], "default_unit": "flux",
                           "footprints_path": str(tmp_path / "f.jsonl"),
                           "units": [{"kind": "flux", "footprint": {"vram_bytes": 1, "ram_bytes": 50}}]})
    monkeypatch.setattr(node, "_alive", lambda: True)
    monkeypatch.setattr(node, "_refresh", lambda: asyncio.sleep(0))
    monkeypatch.setattr(node, "note_measured_hold", lambda: None)
    node.process = type("P", (), {"pid": os.getpid()})()
    node.warming = "flux"
    assert asyncio.run(node.residence())["units"][0]["host_held_bytes"] == 30
    node.warming = None
    assert "host_held_bytes" not in asyncio.run(node.residence())["units"][0]
