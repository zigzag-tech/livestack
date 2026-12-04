"""Fetching a unit's weights from a host that has them (fleet placement increment 5): off by
default, verified blob by blob against its content name, installed in the HF cache layout."""
import hashlib
import io
import os
import time
from pathlib import Path

import pytest

from livestack_node import weights



@pytest.fixture(autouse=True)
def _no_waiting_between_retries(monkeypatch):
    monkeypatch.setattr(weights, "RETRY_S", 0.0)
    monkeypatch.setattr(weights, "RETRIES", 3)

REV = "a" * 40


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
    with pytest.raises(ValueError, match="does not match|interrupted"):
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


def test_a_fetch_without_room_evicts_earlier_fetched_weights_not_in_use(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from livestack_node import hostd
    from livestack_node.planner import Unit
    from livestack_node.unit_catalog import UnitCatalog
    from test_hostd_admit_wait import _Broker

    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path / "ledger"))
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "dst"))
    src = tmp_path / "src"
    make_snapshot(src)
    stale = tmp_path / "stale-weights"
    stale.mkdir()
    (stale / "w.gguf").write_bytes(b"x")
    weights.FetchLedger().record(f"path:{stale}", str(stale), 50 * 10**9)    # fetched earlier
    b = _Broker(grant_after=0)
    b.host_id, b.link_ms, b.link_peers = "dst", {}, ["src=http://src:8799"]
    b.catalog = UnitCatalog()
    b.catalog.observe([("m", Unit("m", {"vram_bytes": 1}, attributes={"class": "llm", "model": "org/m"}),
                        "src", "n")])
    monkeypatch.setattr(hostd, "_http_json", lambda url, timeout=5:
                        weights.manifest("org/m", None, src) if "manifest" in url
                        else {"host": "src", "units": b.catalog.view()})
    monkeypatch.setattr(weights.urllib.request, "urlopen", opener_for(src))
    monkeypatch.setattr(weights, "disk_room", lambda hub=None: 10 * 10**9)
    monkeypatch.setattr(hostd, "WEIGHT_FETCH", "on")
    monkeypatch.setattr(hostd, "WEIGHT_FETCH_MIN_FREE", 20 * 10**9)
    c = TestClient(hostd.build_app(b))
    uid = c.get("/harmony/units").json()["units"][0]["unit_id"]
    started = c.post(f"/harmony/units/{uid}/fetch", json={"from": "src"}).json()
    assert started["started"] and started["evicted"] == [f"path:{stale}"] and not stale.exists()
    for _ in range(100):
        if c.get(f"/harmony/units/{uid}/fetch").json()["state"] != "running":
            break
        time.sleep(0.02)
    assert "hf:org/m@" + "a" * 40 in weights.FetchLedger().entries          # recorded for later


# -- weights that are not a Hugging Face snapshot, and the weight cache (openspec 3.4) ---------

def test_a_weights_path_is_listed_with_sha256_copied_to_the_same_path_and_verified(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    src = tmp_path / "src" / "cosyvoice"
    (src / "sub").mkdir(parents=True)
    (src / "model.pt").write_bytes(b"w" * 3000)
    (src / "sub" / "conf.yaml").write_bytes(b"a: 1")
    m = weights.path_manifest(str(src))
    assert m["kind"] == "path" and {f["path"] for f in m["files"]} == {"model.pt", "sub/conf.yaml"}
    assert weights.path_manifest(str(src))["files"] == m["files"]          # cached, same answer
    dst = tmp_path / "dst" / "cosyvoice"

    def opener(url, timeout=60):
        from urllib.parse import parse_qs, urlparse
        q = parse_qs(urlparse(url).query)
        return io.BytesIO(weights.open_path_file(str(src), q.get("path", [""])[0], [str(src)]).read_bytes())
    out = weights.fetch_path("http://src", str(dst), m["files"], opener=opener)
    assert out["installed"] == 2 and (dst / "sub" / "conf.yaml").read_bytes() == b"a: 1"
    assert weights.fetch_path("http://src", str(dst), m["files"], opener=opener)["kept"] == 2
    sizes = {f["path"]: f["size"] for f in m["files"]}
    with pytest.raises(ValueError, match="sha256"):                # same size, other bytes
        weights.fetch_path("http://src", str(tmp_path / "x"), m["files"],
                           opener=lambda url, timeout=60: io.BytesIO(
                               b"t" * sizes[__import__("urllib.parse").parse.parse_qs(
                                   __import__("urllib.parse").parse.urlparse(url).query).get("path", [""])[0]]))
    with pytest.raises(ValueError, match="interrupted after 8 of"):  # a cut stream says so
        weights.fetch_path("http://src", str(tmp_path / "x"), m["files"],
                           opener=lambda url, timeout=60: io.BytesIO(b"tampered"))
    assert not (tmp_path / "x" / "model.pt").exists()
    with pytest.raises(FileNotFoundError):
        weights.open_path_file(str(src), "../../etc/passwd", [str(src)])
    with pytest.raises(FileNotFoundError):
        weights.open_path_file("/etc", "passwd", [str(src)])        # not a declared weights path


def test_the_cache_evicts_least_recently_served_fetched_weights_never_in_use_ones(tmp_path):
    now = [100.0]
    led = weights.FetchLedger(tmp_path / "ledger.json", clock=lambda: now[0])
    for i, name in enumerate(["old", "mid", "new"]):
        d = tmp_path / name
        d.mkdir()
        (d / "w").write_bytes(b"x")
        now[0] = 100.0 + i
        led.record(f"path:{d}", str(d), 10 * 2**30)
    assert led.victims(15 * 2**30, protected={f"path:{tmp_path / 'old'}"}) == [
        f"path:{tmp_path / 'mid'}", f"path:{tmp_path / 'new'}"]
    now[0] = 200.0
    led.touch([f"path:{tmp_path / 'mid'}"])                      # served again: most recent
    assert led.victims(5 * 2**30, protected=set()) == [f"path:{tmp_path / 'old'}"]
    assert led.victims(100 * 2**30, protected=set()) == []        # not enough even with all
    assert led.evict(f"path:{tmp_path / 'old'}") == 10 * 2**30 and not (tmp_path / "old").exists()
    assert set(weights.FetchLedger(tmp_path / "ledger.json").entries) == {
        f"path:{tmp_path / 'mid'}", f"path:{tmp_path / 'new'}"}


def test_a_relative_weights_path_lands_under_the_local_node_of_the_same_kind(tmp_path, monkeypatch):
    """polytts `models/<checkpoint>`: the same identity on every host, a different directory."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from livestack_node import hostd
    from livestack_node.planner import Unit
    from livestack_node.unit_catalog import UnitCatalog
    from test_hostd_admit_wait import _Broker

    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path / "ledger"))
    src = tmp_path / "src" / "polytts"
    (src / "models" / "ckpt").mkdir(parents=True)
    (src / "models" / "ckpt" / "model.safetensors").write_bytes(b"q" * 2048)
    dst = tmp_path / "dst" / "polytts"
    dst.mkdir(parents=True)
    attrs = {"class": "speech", "task": "text_to_speech", "family": "qwen", "weights_path": "models/ckpt"}
    voice = {"class": "speech", "task": "text_to_speech", "family": "voxcpm"}
    b = _Broker(grant_after=0)
    b.host_id, b.link_ms, b.link_peers = "dst", {}, ["src=http://src:8799"]
    b.catalog = UnitCatalog()
    b.catalog.observe([
        ("qwen", Unit("qwen", {"vram_bytes": 1}, attributes=attrs), "src", "http://src:8100/livestack",
         {"kind": "polytts", "cwd": str(src), "argv": ["py"]}),
        ("voxcpm", Unit("voxcpm", {"vram_bytes": 1}, attributes=voice), "dst", "http://dst:8100/livestack",
         {"kind": "polytts", "cwd": str(dst), "argv": ["py"]})])
    m = weights.path_manifest(str(src / "models" / "ckpt"))
    monkeypatch.setattr(hostd, "_http_json", lambda url, timeout=5: m if "manifest" in url
                        else {"host": "src", "units": b.catalog.view()})

    def opener(url, timeout=60):
        from urllib.parse import parse_qs, urlparse
        rel = parse_qs(urlparse(url).query).get("path", [""])[0]
        return io.BytesIO((src / "models" / "ckpt" / rel).read_bytes())
    monkeypatch.setattr(weights.urllib.request, "urlopen", opener)
    monkeypatch.setattr(hostd, "WEIGHT_FETCH", "on")
    monkeypatch.setattr(hostd, "WEIGHT_FETCH_MIN_FREE", 0.0)
    c = TestClient(hostd.build_app(b))
    uid = next(u["unit_id"] for u in c.get("/harmony/units").json()["units"] if "qwen" in u["names"])
    assert c.post(f"/harmony/units/{uid}/fetch", json={"from": "src"}).json()["started"]
    for _ in range(100):
        if c.get(f"/harmony/units/{uid}/fetch").json()["state"] != "running":
            break
        time.sleep(0.02)
    assert (dst / "models" / "ckpt" / "model.safetensors").read_bytes() == b"q" * 2048
    assert f"path:{dst / 'models' / 'ckpt'}" in weights.FetchLedger().entries


def test_a_broker_drain_waits_for_a_weight_file_it_is_still_sending(tmp_path, monkeypatch):
    """2026-12-03: a drain-restart of the source cut a 4.5 GB fetch at 2.1 GB."""
    pytest.importorskip("fastapi")
    import socket
    import threading
    import urllib.request
    import uvicorn
    from fastapi.responses import StreamingResponse
    from livestack_node import hostd
    from test_hostd_admit_wait import _Broker
    monkeypatch.setenv("LIVESTACK_LEDGER_DIR", str(tmp_path))
    monkeypatch.setenv("LIVESTACK_DRAIN_POLL_S", "0.02")
    app = hostd.build_app(_Broker(grant_after=0))
    release = threading.Event()

    def chunks():
        yield b"x" * 1024
        release.wait(10)
        yield b"y" * 1024
    app.add_api_route("/harmony/weights/file-slow", lambda: StreamingResponse(chunks()))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
    threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True).start()
    while not server.started:
        time.sleep(0.01)
    base = f"http://127.0.0.1:{sock.getsockname()[1]}"
    got = {}
    t = threading.Thread(target=lambda: got.update(n=len(urllib.request.urlopen(base + "/harmony/weights/file-slow").read())))
    t.start()
    import json as _json
    def get(path, method="GET", body=None):
        req = urllib.request.Request(base + path, method=method, data=body,
                                     headers={"content-type": "application/json"})
        return _json.loads(urllib.request.urlopen(req, timeout=10).read())
    for _ in range(200):
        if get("/harmony/admissions")["transfers"] == 1:
            break
        time.sleep(0.01)
    d = get("/harmony/drain", "POST", b'{"scope": "broker"}')
    time.sleep(0.2)
    assert get(f"/harmony/drain/{d['drain_id']}")["state"] == "fencing"
    release.set()
    t.join(5)
    assert got["n"] == 2048
    for _ in range(200):
        if get(f"/harmony/drain/{d['drain_id']}")["state"] == "drained":
            break
        time.sleep(0.02)
    assert get(f"/harmony/drain/{d['drain_id']}")["state"] == "drained"
    server.should_exit = True


def test_a_cut_transfer_resumes_from_its_prefix_and_a_mirror_serves_first(tmp_path):
    """2026-12-03: a 4.5 GB fetch cut at 2.1 GB started over; a nearer copy was ignored."""
    src = tmp_path / "src"
    src.mkdir()
    data = bytes(range(256)) * 400
    (src / "w.bin").write_bytes(data)
    m = weights.path_manifest(str(src))
    asked = []

    class Resp(io.BytesIO):
        status = 200
    def flaky(req, timeout=60):
        url = getattr(req, "full_url", req)
        rng = getattr(req, "headers", {}).get("Range")
        asked.append((url.split("/harmony")[0], rng))
        if url.startswith("http://mirror"):
            raise weights.urllib.error.HTTPError(url, 404, "no", None, None)
        if rng:
            r = Resp(data[int(rng.split("=")[1].rstrip("-")):]); r.status = 206
            return r
        return Resp(data[:30000])                          # the first stream is cut short
    dst = tmp_path / "dst"
    out = weights.fetch_path("http://src", str(dst), m["files"], opener=flaky, mirrors=["http://mirror"])
    assert out["installed"] == 1 and (dst / "w.bin").read_bytes() == data
    assert asked[0][0] == "http://mirror"                  # the nearer copy is asked first
    assert ("http://src", "bytes=30000-") in asked         # resumed, not restarted


def test_a_mirror_finds_the_directory_from_its_nodes_live_reports(tmp_path, monkeypatch):
    pytest.importorskip("fastapi")
    import types
    from fastapi.testclient import TestClient
    from livestack_node import hostd
    from livestack_node.planner import Unit
    from livestack_node.unit_catalog import UnitCatalog
    from test_hostd_admit_wait import _Broker
    mine = tmp_path / "mac" / "polytts"
    (mine / "models" / "ckpt").mkdir(parents=True)
    (mine / "models" / "ckpt" / "w.bin").write_bytes(b"w" * 100)
    b = _Broker(grant_after=0)
    b.host_id, b.link_ms, b.link_peers = "mac", {}, []
    b.catalog = UnitCatalog()
    b.catalog.observe([("qwen", Unit("qwen", {"vram_bytes": 1}, attributes={
        "class": "speech", "weights_path": "models/ckpt"}), "xc", "http://xc:8100/livestack",
        {"kind": "polytts", "cwd": "/elsewhere"})])
    b.peers = [types.SimpleNamespace(base="http://mac:8100/livestack",
                                     _snap={"launch": {"kind": "polytts", "cwd": str(mine)}, "units": []})]
    monkeypatch.setattr(hostd, "WEIGHT_FETCH", "on")
    c = TestClient(hostd.build_app(b))
    uid = c.get("/harmony/units").json()["units"][0]["unit_id"]
    r = c.get(f"/harmony/weights/path-file?unit_id={uid}&path=w.bin")
    assert r.status_code == 200 and r.content == b"w" * 100


def test_served_weights_are_marked_kept_for_disk_cleaners(tmp_path):
    """xc-tower 2026-12-02: a served unit's pinned snapshot (gated LocateAnything-3B) was reaped
    as an idle cache. Harmony marks what it serves with diskreap's keep marker."""
    from livestack_node.weights import KEEP_MARKER, mark_kept, repo_dir
    hub = tmp_path / "hub"
    repo = repo_dir("nvidia/LocateAnything-3B", hub)
    (repo / "snapshots" / "c32291ca").mkdir(parents=True)
    root = tmp_path / "models" / "qwen"
    root.mkdir(parents=True)
    missing = tmp_path / "absent"
    assert mark_kept([repo, root, missing], "Harmony: served") == [str(repo), str(root)]
    assert (repo / KEEP_MARKER).read_text().startswith("Harmony") and (root / KEEP_MARKER).exists()
    assert mark_kept([repo], "again") == []                      # idempotent
    assert not missing.exists()


def _healing_broker(tmp_path, monkeypatch, src_has):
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
    b.catalog.observe([("m", Unit("m", {"vram_bytes": 1},
                                  attributes={"class": "llm", "model": "org/m", "revision": REV}),
                        "dst", "http://dst:1/livestack"),
                       ("ident", Unit("ident", {"vram_bytes": 1},
                                      attributes={"class": "llm", "model": "org/identity-only"}),
                        "dst", "http://dst:1/livestack")])
    asked = []

    def http_json(url, timeout=5):
        if "manifest" in url:
            if not src_has:
                raise OSError("404")
            return weights.manifest("org/m", REV, src)
        return {"host": "src", "units": b.catalog.view()}
    monkeypatch.setattr(hostd, "_http_json", http_json)
    monkeypatch.setattr(hostd, "_post_json", lambda url, body, timeout=30: asked.append((url, body)) or {})
    monkeypatch.setattr(weights.urllib.request, "urlopen", opener_for(src))
    monkeypatch.setattr(hostd, "WEIGHT_FETCH", "on")
    monkeypatch.setattr(hostd, "WEIGHT_FETCH_MIN_FREE", 0.0)
    app = hostd.build_app(b)
    return app, TestClient(app), asked


def test_a_served_units_missing_weights_are_fetched_again_from_a_peer_that_has_them(tmp_path, monkeypatch):
    """OpenSpec 3.4b: a missing snapshot heals itself instead of failing every load
    (xc-tower 2026-12-04: LocateAnything-3B reaped, every perception warm failed)."""
    app, c, asked = _healing_broker(tmp_path, monkeypatch, src_has=True)
    started = app.state.heal_missing()
    assert started and started[0][:2] == ("org/m", "http://src:8799") and started[0][2] is True
    uid = next(u["unit_id"] for u in c.get("/harmony/units").json()["units"]
               if u["identity"]["attributes"]["model"] == "org/m")
    for _ in range(100):
        state = c.get(f"/harmony/units/{uid}/fetch").json()
        if state["state"] != "running":
            break
        time.sleep(0.02)
    assert state["state"] == "done" and weights.snapshot("org/m", REV) is not None
    assert app.state.heal_missing() == [] and asked == []


def test_when_no_peer_has_them_a_peer_is_asked_to_stage_them_with_its_own_credential(tmp_path, monkeypatch):
    app, c, asked = _healing_broker(tmp_path, monkeypatch, src_has=False)
    assert app.state.heal_missing() == [("org/m", "http://src:8799", "staging")]
    assert asked == [("http://src:8799/harmony/weights/stage", {"model": "org/m", "revision": REV})]
    assert app.state.heal_missing() == []              # asked once; fetched when it appears
