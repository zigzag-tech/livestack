"""Card-agnostic managed-worker installations (xc-tower-ubuntu 2026-12-04: drama3 pinned to
GPU1 by its installation while GPU0 was empty)."""
import pytest

from livestack_node.installation import (ASSIGNED, bind_device, card_agnostic,
                                         installation_digest)

GPU0 = "GPU-47a5f0db-5be3-6256-3b6f-14f1ff8742d8"
GPU1 = "GPU-ad09a6ed-53fa-ab11-be9a-1ef205b05b97"
PINNED = {"port": 28227, "modelManifestSha256": "23b8", "cudaVisibleDevice": GPU1,
          "deviceId": "xc-tower-ubuntu/a46c4c2e", "installationDigest": "e9eb"}


def test_a_pinned_installation_runs_only_on_its_card():
    assert bind_device(PINNED, GPU1, GPU1) == GPU1[4:]
    with pytest.raises(RuntimeError, match="differs from installed"):
        bind_device(PINNED, GPU0, GPU0)


def test_the_card_agnostic_form_runs_on_whichever_card_it_is_given():
    cfg = card_agnostic(PINNED)
    assert cfg["cudaVisibleDevice"] == ASSIGNED and "deviceId" not in cfg
    assert bind_device(cfg, GPU0, GPU0) == GPU0[4:]
    assert bind_device(cfg, GPU1, GPU1) == GPU1[4:]


def test_the_digest_ignores_the_card_and_pins_everything_else():
    cfg = card_agnostic(PINNED)
    assert installation_digest({**cfg, "deviceId": "x/other"}) == cfg["installationDigest"]
    with pytest.raises(RuntimeError, match="digest"):
        bind_device({**cfg, "modelManifestSha256": "changed"}, GPU0, GPU0)


def test_an_assigned_installation_needs_exactly_the_one_card_it_was_given():
    cfg = card_agnostic(PINNED)
    for visible in (None, "", f"{GPU0},{GPU1}"):
        with pytest.raises(RuntimeError, match="exactly one"):
            bind_device(cfg, visible, GPU0)
    with pytest.raises(RuntimeError, match="not the card"):
        bind_device(cfg, GPU1, GPU0)


def test_one_installation_on_two_cards_is_one_producer():
    """histo keys cached takes by the receipt's configurationSha256 and refuses to mix
    producers: a card-agnostic installation names the same one on any card or host."""
    import hashlib, json
    from livestack_node.installation import configuration_sha256
    a = card_agnostic(PINNED)
    assert configuration_sha256({**a, "deviceId": "zz-tower0/2aef6b61"}) == configuration_sha256(a) \
        == a["installationDigest"]
    full = hashlib.sha256(json.dumps(PINNED, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert configuration_sha256(PINNED) == full          # pinned: unchanged, the whole config


def test_a_materialized_config_is_the_same_producer_as_its_template_on_any_card():
    """The process node writes, per start, the template with the card it assigned, for a
    worker that only reads pinned configs (drama3's installed polytts)."""
    from livestack_node.installation import configuration_sha256
    t = card_agnostic({**PINNED, "sourceIdentity": {"commit": "ee73", "harmonyCommit": "old",
                                                     "runtimeAssetArchiveSha256": "a"}})
    on0 = {**t, "cudaVisibleDevice": GPU0, "deviceId": "x/4bac2869", "assignedFrom": t["installationDigest"]}
    on1 = {**t, "cudaVisibleDevice": GPU1, "deviceId": "x/a46c4c2e", "assignedFrom": t["installationDigest"]}
    upgraded = {**on1, "sourceIdentity": {**t["sourceIdentity"], "harmonyCommit": "new",
                                          "runtimeAssetArchiveSha256": "b"}}
    assert configuration_sha256(t) == configuration_sha256(on0) == configuration_sha256(on1) \
        == configuration_sha256(upgraded)
    native = {**on1, "sourceIdentity": {**t["sourceIdentity"], "commit": "other"}}
    assert configuration_sha256(native) != configuration_sha256(t)    # a native change is a new producer


def test_the_process_node_materializes_the_assigned_card(tmp_path, monkeypatch):
    import json
    from livestack_node import process_node
    from livestack_node.process_node import ProcessNode
    monkeypatch.setenv("LIVESTACK_MACHINE_ID", "xc-tower-ubuntu")
    monkeypatch.setattr(process_node.subprocess, "run", lambda *a, **k: type(
        "R", (), {"stdout": f"{GPU0}, 24576, 24000\n{GPU1}, 24576, 1000\n"})())
    template = tmp_path / "worker.json"
    template.write_text(json.dumps(card_agnostic(PINNED)))
    n = ProcessNode(dict(host_id="xc-tower-ubuntu-polytts-drama3", node_id="x:1", kind="polytts",
                         device_candidates="auto", port=0, worker_port=1, argv=["true"], env={},
                         default_unit="d", units=[{"kind": "d", "footprint": {"vram_bytes": 1}}],
                         footprints_file="/nonexistent/fp.jsonl",
                         assigned_worker_config={"template": str(template),
                                                 "env": "POLYTTS_MANAGED_JOBS_CONFIG"}))
    n.devices = ("xc-tower-ubuntu/4bac2869",)
    env = n.assigned_worker_config()
    written = json.loads(open(env["POLYTTS_MANAGED_JOBS_CONFIG"]).read())
    assert written["cudaVisibleDevice"] == GPU0 and written["deviceId"] == "xc-tower-ubuntu/4bac2869"
    assert written["assignedFrom"] == card_agnostic(PINNED)["installationDigest"]
    bind_device(card_agnostic(PINNED), GPU0, GPU0)      # the template itself still verifies
