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
