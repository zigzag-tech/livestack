"""Fetching a unit's weights from a host that has them (fleet placement increment 5): off by
default, verified blob by blob against its content name, installed in the HF cache layout."""
import hashlib
import io
import os
import time
from pathlib import Path

import pytest

from livestack_node import weights


def make_snapshot(hub: Path, model="org/m", rev="a" * 40, files=None):
    repo = hub / ("models--" + model.replace("/", "--"))
    (repo / "blobs").mkdir(parents=True)
    snap = repo / "snapshots" / rev
    snap.mkdir(parents=True)
    (repo / "refs").mkdir()
    (repo / "refs" / "main").write_text(rev)
    for rel, data in (files or {"model.safetensors": b"x" * 1000, "config.json": b"{}"}).items():
        if rel.endswith(".json"):
            blob = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
        else:
            blob = hashlib.sha256(data).hexdigest()
        (repo / "blobs" / blob).write_bytes(data)
        (snap / rel).symlink_to(os.path.relpath(repo / "blobs" / blob, snap))
    return repo


def opener_for(src_hub):
    def opener(url, timeout=60):
        from urllib.parse import parse_qs, urlparse
        q = parse_qs(urlparse(url).query)
        path = weights.open_file(q["model"][0], q["revision"][0], q["path"][0], src_hub)
        return io.BytesIO(path.read_bytes())
    return opener


def test_a_snapshot_is_copied_verified_and_laid_out_as_the_hf_cache(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    make_snapshot(src)
    m = weights.manifest("org/m", None, src)
    assert m["revision"] == "a" * 40 and {f["path"] for f in m["files"]} == {"model.safetensors", "config.json"}
    out = weights.fetch("http://src", "org/m", m["revision"], m["files"], hub=dst, opener=opener_for(src))
    assert out["installed"] == 2
    got = weights.manifest("org/m", None, dst)
    assert got["files"] == m["files"]                         # same blobs, same layout
    assert (dst / "models--org--m" / "snapshots" / ("a" * 40) / "model.safetensors").read_bytes() == b"x" * 1000
    again = weights.fetch("http://src", "org/m", m["revision"], m["files"], hub=dst, opener=opener_for(src))
    assert again["installed"] == 0 and again["kept"] == 2


def test_a_file_that_does_not_match_its_blob_name_is_never_installed(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    make_snapshot(src)
    m = weights.manifest("org/m", None, src)

    def lying(url, timeout=60):
        return io.BytesIO(b"tampered")
    with pytest.raises(ValueError, match="does not match"):
        weights.fetch("http://src", "org/m", m["revision"], m["files"], hub=dst, opener=lying)
    assert not any((dst / "models--org--m" / "blobs").glob("[0-9a-f]*[0-9a-f]"))


def test_only_cache_blobs_are_served(tmp_path):
    src = tmp_path / "src"
    make_snapshot(src)
    with pytest.raises(FileNotFoundError):
        weights.open_file("org/m", "a" * 40, "../../refs/main", src)


def test_the_endpoints_are_off_by_default_and_fetch_by_hand_when_on(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from livestack_node import hostd
    from livestack_node.planner import Unit
    from livestack_node.unit_catalog import UnitCatalog
    from test_hostd_admit_wait import _Broker

    src = tmp_path / "src"
    make_snapshot(src)
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "dst"))
    b = _Broker(grant_after=0)
    b.host_id, b.link_ms = "dst", {}
    b.link_peers = ["src=http://src:8799"]
    b.catalog = UnitCatalog()
    b.catalog.observe([("m", Unit("m", {"vram_bytes": 1}, attributes={"class": "llm", "model": "org/m"}),
                        "src", "n")])
    monkeypatch.setattr(hostd, "_http_json", lambda url, timeout=5:
                        weights.manifest("org/m", None, src) if "manifest" in url
                        else {"host": "src", "units": b.catalog.view()})
    monkeypatch.setattr(weights.urllib.request, "urlopen", opener_for(src))
    c = TestClient(hostd.build_app(b))
    uid = c.get("/harmony/units").json()["units"][0]["unit_id"]
    monkeypatch.setattr(hostd, "WEIGHT_FETCH", "off")
    assert c.post(f"/harmony/units/{uid}/fetch", json={"from": "src"}).status_code == 403
    monkeypatch.setattr(hostd, "WEIGHT_FETCH", "on")
    monkeypatch.setattr(hostd, "WEIGHT_FETCH_MIN_FREE", 0.0)
    started = c.post(f"/harmony/units/{uid}/fetch", json={"from": "src"}).json()
    assert started["started"] and started["total"] == 1002
    for _ in range(100):
        state = c.get(f"/harmony/units/{uid}/fetch").json()
        if state["state"] != "running":
            break
        time.sleep(0.02)
    assert state["state"] == "done" and state["installed"] == 2, state
    monkeypatch.setattr(hostd, "WEIGHT_FETCH_MIN_FREE", 1e18)
    refused = c.post(f"/harmony/units/{uid}/fetch", json={"from": "src"}).json()
    assert not refused["started"] and "minimum" in refused["refusal"]
