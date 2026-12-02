"""Measured footprints, first step: a resident unit's per-card hold is read from the
driver, reported as the split's shares, and a total above the declared footprint raises
it (`measured-load`), kept across restarts. FLUX depth declared 38 GB and held 41.5 GB
over two cards on xc-tower-ubuntu (2026-12-02); the 6.2 GiB beyond its share was booked
as a foreign tenant."""
import types

import livestack_node.process_node as pn
from livestack_node.process_node import ProcessNode

MIB = 1048576
CARDS = {"h/a": {"id": "h/a", "uuid": "GPU-a"}, "h/b": {"id": "h/b", "uuid": "GPU-b"}}


def node(tmp_path, monkeypatch, held):
    cfg = dict(host_id="h", node_id="h:1", kind="imagegen", device_id="h/a", port=0,
               worker_port=1, argv=["true"], env={}, default_unit="flux",
               units=[{"kind": "flux", "footprint": {"vram_bytes": 38_000_000_000}}],
               needs_file=str(tmp_path / "needs.json"))
    n = ProcessNode(cfg)
    n.cards = CARDS
    n.devices = ("h/a", "h/b")
    n.shares = {"h/a": {"vram_bytes": 25.77e9}, "h/b": {"vram_bytes": 12.23e9}}
    n.resident = {"flux"}
    n.process = types.SimpleNamespace(pid=100, returncode=None)
    monkeypatch.setattr(pn, "process_tree", lambda pid: {100, 101})
    monkeypatch.setattr(pn, "gpu_process_memory", lambda: held)
    monkeypatch.setattr(n, "_alive", lambda: True)
    return n, cfg


def test_a_resident_units_hold_raises_its_footprint_and_its_shares(tmp_path, monkeypatch):
    held = [(101, 21620 * MIB, "GPU-a"), (101, 17138 * MIB, "GPU-b"), (999, 4000 * MIB, "GPU-b")]
    n, cfg = node(tmp_path, monkeypatch, held)
    n.note_measured_hold()
    total = (21620 + 17138) * MIB
    assert n.rows["flux"]["footprint"]["vram_bytes"] == total
    assert n.rows["flux"]["footprint_source"] == "measured-load"
    assert n.shares["h/b"]["vram_bytes"] == 17138 * MIB          # not the grant's 12.23 GB
    assert n.shares["h/a"]["vram_bytes"] == 25.77e9               # never below the grant
    again = ProcessNode(cfg)
    assert again.rows["flux"]["footprint"]["vram_bytes"] == total
    assert again.rows["flux"]["footprint_source"] == "measured-load"


def test_a_hold_within_the_footprint_changes_nothing(tmp_path, monkeypatch):
    n, _ = node(tmp_path, monkeypatch, [(101, 15000 * MIB, "GPU-a"), (101, 15000 * MIB, "GPU-b")])
    n.note_measured_hold()
    assert n.rows["flux"]["footprint"]["vram_bytes"] == 38_000_000_000
    assert "footprint_source" not in n.rows["flux"]


def test_the_proxy_timeout_is_the_configured_one(tmp_path):
    cfg = dict(host_id="h", node_id="h:2", kind="imagegen", device_id="h/a", port=0,
               worker_port=1, argv=["true"], env={}, default_unit="flux", proxy_timeout_s=7200,
               units=[{"kind": "flux", "footprint": {"vram_bytes": 1}}],
               needs_file=str(tmp_path / "n.json"))
    assert ProcessNode(cfg).http.timeout.read == 7200


def test_measurements_are_kept_per_card_layout_and_host_ram_with_them(tmp_path, monkeypatch):
    held = [(101, 21620 * MIB, "GPU-a"), (101, 17138 * MIB, "GPU-b")]
    n, cfg = node(tmp_path, monkeypatch, held)
    n.note_measured_hold()
    n.note_host_peak("flux", {"resident": 24_000_000_000, "swap": 0, "pinned": 2_000_000_000})
    n._needs_saved_at = 0.0
    n._save_needs()
    again = ProcessNode(cfg)
    import asyncio
    monkeypatch.setattr(again, "_refresh", lambda: asyncio.sleep(0))
    rows = asyncio.run(again.residence())["units"]
    row = rows[0]
    assert row["footprint_by_cards"] == {"2": {"vram_bytes": (21620 + 17138) * MIB}}
    assert row["footprint"]["ram_bytes"] == 24_000_000_000
    assert row["host_ram_source"] == "measured-resident"
    assert row["pinned_bytes"] == 2_000_000_000
