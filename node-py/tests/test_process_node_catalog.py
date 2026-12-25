"""A process node generated from a unit catalog row (openspec 3.5): nodes report how they
start their worker, the catalog keeps it per serving node, and a config for another host is
written from the row, or refused with the paths that host lacks."""
import json

from livestack_node.catalog_node import config_for, main, pick_launch
from livestack_node.planner import Unit
from livestack_node.process_node import ProcessNode, launch_recipe
from livestack_node.unit_catalog import UnitCatalog

GB = 1_000_000_000


def node_cfg(tmp_path):
    return dict(host_id="a", node_id="a:8210", kind="imagegen", port=8210, worker_port=28210,
                argv=[str(tmp_path / "python"), "-m", "worker"], cwd=str(tmp_path),
                env={"HF_HOME": "/hf", "WORKER_TOKEN": "s3cret"}, default_unit="qwen_image",
                units=[{"kind": "qwen_image", "footprint": {"vram_bytes": 20 * GB}}],
                caller_token_file="/tok", footprints_file=str(tmp_path / "fp.jsonl"))


def test_a_node_reports_its_recipe_without_credentials(tmp_path):
    r = launch_recipe(node_cfg(tmp_path))
    assert r["argv"][1:] == ["-m", "worker"] and r["worker_port"] == 28210 and r["port_hint"] == 8210
    assert r["env"] == {"HF_HOME": "/hf"} and r["caller_token_file"] == "/tok"
    assert "host_id" not in r and "node_id" not in r and r["units"][0]["kind"] == "qwen_image"


def catalog_row(tmp_path):
    cat = UnitCatalog()
    unit = Unit("qwen_image", {"vram_bytes": 20 * GB}, attributes={"class": "imagegen", "task": "text_to_image"})
    cat.observe([("qwen_image", unit, "a", "http://a:8210/livestack", launch_recipe(node_cfg(tmp_path)))])
    return cat.view()[0]


def test_a_config_for_another_host_is_written_from_the_row_and_runs(tmp_path):
    (tmp_path / "python").write_text("")
    row = catalog_row(tmp_path)
    launch, kind, why = pick_launch(row, "b")
    assert launch and kind == "qwen_image" and not why
    cfg = config_for(row, "b", launch, kind, node_host="100.64.0.9")
    assert cfg["host_id"] == "b" and cfg["node_id"] == "b:8210" and cfg["worker_port"] == 28210
    assert cfg["units"][0]["kind"] == "qwen_image" and cfg["default_unit"] == "qwen_image"
    assert cfg.get("announce_url") is None and "WORKER_TOKEN" not in cfg["env"]   # none in the source
    cfg["footprints_file"] = str(tmp_path / "b.jsonl")
    assert ProcessNode(cfg).rows["qwen_image"]["footprint"]["vram_bytes"] == 20 * GB


def test_a_recipe_whose_paths_are_absent_here_is_refused_with_them(tmp_path):
    row = catalog_row(tmp_path)                          # no interpreter written
    launch, _, why = pick_launch(row, "b")
    assert launch is None and str(tmp_path / "python") in why


def test_the_command_writes_the_config(tmp_path, monkeypatch):
    (tmp_path / "python").write_text("")
    row = catalog_row(tmp_path)
    import io
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda url, timeout=0: io.BytesIO(json.dumps({"units": [row]}).encode()))
    out = tmp_path / "cfg.json"
    assert main([row["unit_id"], "--host-id", "b", "--out", str(out), "--port", "8310"]) == 0
    assert json.loads(out.read_text())["port"] == 8310
    assert main(["nope", "--host-id", "b", "--out", str(out)]) == 2


def test_a_hosts_files_are_regenerated_from_the_catalog_and_checked_against_the_ones_in_place(tmp_path):
    """openspec 3.5: the catalog, not a hand-kept file, is where a host's units come from."""
    from livestack_node.catalog_node import compare, current_files, host_files
    cfg = node_cfg(tmp_path)
    cfg["announce_url"] = "http://a:8210/livestack"
    secret = dict(cfg)
    cfg["env"] = {"HF_HOME": "/hf"}       # a credential in env cannot be regenerated (below)
    cat = UnitCatalog()
    unit = Unit("qwen_image", {"vram_bytes": 20 * GB}, attributes={"class": "imagegen"})
    llm_rows = [{"name": "inkling_mini", "model": "m", "port": 8192, "footprint_gb": 22,
                 "attributes": {"class": "llm"}}]
    cat.observe([("qwen_image", unit, "a", "http://a:8210/livestack", launch_recipe(cfg)),
                 ("inkling_mini", Unit("inkling_mini", {"vram_bytes": 1}, attributes={"class": "llm"}), "a",
                  "http://a:8188/livestack", {"kind": "harmony-llm", "units": llm_rows})])
    files = host_files(cat.view(), "a")
    assert set(files) == {"node-8210.json", "llm-units.json"} and files["llm-units.json"] == llm_rows
    d = tmp_path / "configs"
    d.mkdir()
    (d / "harmony-image.json").write_text(json.dumps(cfg))
    (tmp_path / "llm-units.json").write_text(json.dumps(llm_rows))
    assert compare(files, current_files(str(d), str(tmp_path / "llm-units.json"))) == []
    cfg["idle_seconds"] = 5                                        # a hand edit is caught
    (d / "harmony-image.json").write_text(json.dumps(cfg))
    assert compare(files, current_files(str(d), str(tmp_path / "llm-units.json"))) == [
        "node-8210.json: differs in ['idle_seconds']"]
    (d / "harmony-image.json").write_text(json.dumps(secret))     # WORKER_TOKEN in env
    assert "env" in compare(files, current_files(str(d), str(tmp_path / "llm-units.json")))[0]


def test_a_node_listed_under_two_addresses_is_generated_from_its_latest_report(tmp_path):
    from livestack_node.catalog_node import host_files
    new = node_cfg(tmp_path)
    old = {**new, "idle_seconds": 1}
    rows = [{"unit_id": "u", "served_by": {
        "a|http://127.0.0.1:8210/livestack": {"host": "a", "node": "http://127.0.0.1:8210/livestack",
                                              "last_seen": 1.0, "launch": launch_recipe(old)},
        "a|http://10.0.0.1:8210/livestack": {"host": "a", "node": "http://10.0.0.1:8210/livestack",
                                             "last_seen": 2.0, "launch": launch_recipe(new)}}}]
    assert "idle_seconds" not in host_files(rows, "a")["node-8210.json"] or \
        host_files(rows, "a")["node-8210.json"].get("idle_seconds") == new.get("idle_seconds")
