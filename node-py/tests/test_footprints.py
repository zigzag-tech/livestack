"""The measured-footprint store (openspec harmony-fleet-units-measured-footprints-drain 1.1):
one sample per load, keyed by unit and card layout; a figure grows at once on a larger
sample and comes down only after `window` smaller ones; the file is bounded."""
import json
import types

import livestack_node.process_node as pn
from livestack_node.process_node import FootprintStore, ProcessNode

GB = 1_000_000_000
MIB = 1048576


def test_a_figure_grows_at_once_and_decays_only_after_window_smaller_loads(tmp_path):
    s = FootprintStore(tmp_path / "fp.jsonl", window=3)
    assert s.append("flux", 2, vram_bytes=40 * GB, per_card=[22 * GB, 18 * GB])
    assert s.append("flux", 2, vram_bytes=43 * GB)                    # grows at once
    assert not s.append("flux", 2, vram_bytes=41 * GB)
    assert not s.append("flux", 2, vram_bytes=41 * GB)
    assert s.figure("flux", 2)["vram_bytes"] == 43 * GB
    assert s.append("flux", 2, vram_bytes=41 * GB)                    # 3 smaller: decays
    assert s.figure("flux", 2)["vram_bytes"] == 41 * GB
    assert s.figure("flux", 1) is None                                # layouts are separate


def test_samples_survive_a_restart_corrupt_lines_are_skipped_and_the_file_is_bounded(tmp_path):
    p = tmp_path / "fp.jsonl"
    s = FootprintStore(p, window=2, max_lines=10)
    for i in range(30):
        s.append("u", 1, vram_bytes=GB + i)
    with open(p, "a") as fh:
        fh.write("not json\n")
    assert len(p.read_text().splitlines()) <= 11
    again = FootprintStore(p, window=2)
    assert again.figure("u", 1)["vram_bytes"] == GB + 29 and again.figure("u", 1)["samples"] == 2


def test_samples_under_an_older_declaration_do_not_count(tmp_path):
    s = FootprintStore(tmp_path / "fp.jsonl")
    s.append("flux", 2, vram_bytes=43 * GB, declared=38 * GB)
    assert s.figure("flux", 2, declared=38 * GB)["vram_bytes"] == 43 * GB
    assert s.figure("flux", 2, declared=45 * GB) is None


def _node(tmp_path, monkeypatch, held):
    cfg = dict(host_id="h", node_id="h:1", kind="imagegen", device_id="h/a", port=0, worker_port=1,
               argv=["true"], env={}, default_unit="flux", footprints_file=str(tmp_path / "fp.jsonl"),
               units=[{"kind": "flux", "footprint": {"vram_bytes": 38 * GB}}])
    n = ProcessNode(cfg)
    n.cards = {"h/a": {"id": "h/a", "uuid": "GPU-a"}, "h/b": {"id": "h/b", "uuid": "GPU-b"}}
    n.devices = ("h/a", "h/b")
    n.resident = {"flux"}
    n.process = types.SimpleNamespace(pid=100, returncode=None)
    monkeypatch.setattr(pn, "process_tree", lambda pid: {100})
    monkeypatch.setattr(pn, "gpu_process_memory", lambda: held)
    monkeypatch.setattr(n, "_alive", lambda: True)
    return n, cfg


def test_one_load_is_one_sample_and_a_smaller_load_is_counted_when_it_ends(tmp_path, monkeypatch):
    held = [(100, 22000 * MIB, "GPU-a"), (100, 20000 * MIB, "GPU-b")]
    n, cfg = _node(tmp_path, monkeypatch, held)
    for _ in range(3):
        n._measured_at = 0.0
        n.note_measured_hold()
    n._end_episode()
    lines = [json.loads(l) for l in (tmp_path / "fp.jsonl").read_text().splitlines()]
    assert len(lines) == 1 and lines[0]["shape"] == 2 and lines[0]["source"] == "measured-load"
    assert n.rows["flux"]["footprint"]["vram_bytes"] == 42000 * MIB
    held[:] = [(100, 20000 * MIB, "GPU-a"), (100, 19000 * MIB, "GPU-b")]
    n._measured_at = 0.0
    n.note_measured_hold()
    n._end_episode()                                    # the smaller load is a sample too
    assert len((tmp_path / "fp.jsonl").read_text().splitlines()) == 2
    assert ProcessNode(cfg).rows["flux"]["footprint"]["vram_bytes"] == 42000 * MIB   # max of last N


def test_a_needs_file_from_before_the_store_is_moved_into_it_once(tmp_path, monkeypatch):
    monkeypatch.setattr(pn.Path, "home", lambda: tmp_path)
    old = tmp_path / ".cache" / "livestack" / "needs-h-1.json"
    old.parent.mkdir(parents=True)
    old.write_text(json.dumps({"flux": {"declared": 38 * GB, "vram_bytes": 40_200_000_000,
                                        "source": "measured-load", "ram_bytes": 26_500_000_000,
                                        "shapes": {"2": {"vram_bytes": 40_200_000_000,
                                                         "per_card": [21 * GB, 19 * GB]}}}}))
    n, cfg = _node(tmp_path, monkeypatch, [])
    assert n.rows["flux"]["footprint"]["vram_bytes"] == 40_200_000_000
    assert not old.exists() and old.with_name(old.name + ".migrated").exists()
    assert n.store.figure("flux", 2)["ram_bytes"] == 26_500_000_000


def test_the_ledger_records_a_footprint_change_and_a_hold_that_disagrees_once_each():
    """Spec: a resident unit holding 2 GB beyond its footprint is a discrepancy event naming
    the unit, the card and the difference; the next measurement raises the footprint."""
    from livestack_node.hostbroker import HostBroker
    from livestack_node.planner import Device
    b = HostBroker([Device("h/a", "h", capacity={"vram_bytes": 24 * GB}, reserved={"vram_bytes": 0})], [])
    row = {"kind": "flux", "resident": True, "footprint": {"vram_bytes": 38 * GB},
           "held": {"h/a": 22 * GB, "h/b": 18 * GB}}
    b.peers = [types.SimpleNamespace(base="http://n", _snap={"device_id": "h/a", "units": [row]})]
    b._footprint_events()
    b._footprint_events()                                          # once, not every plan
    events = [e for e in b.reservations.events if e["type"].startswith("footprint")]
    assert [e["type"] for e in events] == ["footprint_discrepancy"]
    assert events[0]["device"] == "h/a" and events[0]["unit"] == "flux"
    assert events[0]["difference_bytes"] == 2 * GB
    row["footprint"] = {"vram_bytes": 40 * GB}
    row["footprint_source"] = "measured-load"
    b._footprint_events()
    types_ = [e["type"] for e in b.reservations.events if e["type"].startswith("footprint")]
    assert types_ == ["footprint_discrepancy", "footprint"]          # now within tolerance
    assert b.reservations.events[-1]["to_bytes"] == 40 * GB


def test_a_request_without_the_workers_credential_is_refused_before_admission(tmp_path):
    """2026-12-03: one was admitted, loaded FLUX for five minutes, then got the worker's 401."""
    import asyncio
    import httpx
    from livestack_node.process_node import create_app
    token = tmp_path / "worker.token"
    token.write_text("s3cret\n")
    cfg = dict(host_id="h", node_id="h:9", kind="imagegen", device_id="h/a", port=0, worker_port=1,
               argv=["true"], env={}, default_unit="flux", footprints_file=str(tmp_path / "fp.jsonl"),
               caller_token_file=str(token), units=[{"kind": "flux", "footprint": {"vram_bytes": 1}}])
    n = ProcessNode(cfg)
    admitted = []

    async def begin(unit, **kw):
        admitted.append(unit)
        raise RuntimeError("stop after admission")
    n.begin = begin

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(n), raise_app_exceptions=False),
                                     base_url="http://n") as c:
            bad = await c.post("/v1/images/generations", json={"prompt": "x"})
            good = await c.post("/v1/images/generations", json={"prompt": "x"},
                                headers={"Authorization": "Bearer s3cret"})
            return bad.status_code, good.status_code
    bad, _ = asyncio.run(go())
    assert bad == 401 and admitted == ["flux"]            # only the credentialed one was admitted


def test_a_single_card_node_measures_what_its_worker_holds(tmp_path, monkeypatch):
    cfg = dict(host_id="h", node_id="h:7", kind="polytts", device_id="h/g0", port=0, worker_port=1,
               argv=["true"], env={}, default_unit="qwen", footprints_file=str(tmp_path / "fp.jsonl"),
               units=[{"kind": "qwen", "footprint": {"vram_bytes": 8_700_000_000}}])
    n = ProcessNode(cfg)
    assert n.cards is None and len(n.devices) == 1
    n.resident = {"qwen"}
    n.process = types.SimpleNamespace(pid=100, returncode=None)
    monkeypatch.setattr(pn, "process_tree", lambda pid: {100, 101})
    monkeypatch.setattr(pn, "gpu_process_memory", lambda: [(101, 8970 * MIB, "GPU-x"), (999, 22000 * MIB, "GPU-x")])
    monkeypatch.setattr(n, "_alive", lambda: True)
    n.note_measured_hold()
    assert n.rows["qwen"]["footprint"]["vram_bytes"] == 8970 * MIB
    assert n.rows["qwen"]["footprint_source"] == "measured-load"
