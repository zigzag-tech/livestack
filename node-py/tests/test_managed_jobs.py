"""The managed speech/music job system ported onto main (from agent/drama3-* 2026-10-19..21,
installed as drama3's runtime on xc-tower-ubuntu), with card-agnostic installations."""
import hashlib

import pytest

from livestack_node.coordinator import ActiveConsumerLeaseError
from livestack_node.tts.jobs import expected_device
from livestack_node.tts.protocol import validate_base_request, validate_request

GPU0 = "GPU-47a5f0db-5be3-6256-3b6f-14f1ff8742d8"


def body(**over):
    b = {"jobId": "j1", "ownerId": "histo:gettysburg:directed-narration", "text": "Four score",
         "language": "en", "voiceId": "v", "referenceSha256": "a" * 64,
         "controls": {"durationFactor": 1.0, "emotionAlpha": 0.5, "intervalSilenceMs": 100,
                      "maxTextTokensPerSegment": 120, "seed": 7}}
    b.update(over)
    return b


def test_the_speech_protocol_is_closed():
    assert validate_request(body())["jobId"] == "j1"
    with pytest.raises(ValueError):
        validate_request({**body(), "extra": 1})
    with pytest.raises(ValueError):
        validate_request(body(language="xx"))
    with pytest.raises(ValueError):
        validate_request(body(controls={**body()["controls"], "seed": -1}))
    unconditioned = {k: v for k, v in body().items() if k not in ("voiceId", "referenceSha256")}
    unconditioned["voiceMode"] = "unconditioned"
    assert validate_base_request(unconditioned, unconditioned=True)


def test_a_job_checks_its_grant_against_the_installed_or_the_assigned_card(monkeypatch):
    assert expected_device({"deviceId": "xc-tower-ubuntu/a46c4c2e"}) == "xc-tower-ubuntu/a46c4c2e"
    monkeypatch.setenv("LIVESTACK_MACHINE_ID", "xc-tower-ubuntu")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", GPU0)
    want = "xc-tower-ubuntu/" + hashlib.sha256(GPU0[4:].encode()).hexdigest()[:8]
    assert expected_device({"cudaVisibleDevice": "assigned"}) == want == "xc-tower-ubuntu/4bac2869"


def test_a_unit_with_an_accepted_consumer_lease_is_not_evicted():
    from livestack_node import LivestackCoordinator, ManagedUnit, ModelManager, ResidencyPolicy, noop_free
    coord = LivestackCoordinator("h", coload=True, usage_ttl_seconds=120, clock=lambda: 1000.0)
    unit = ManagedUnit("drama3", loader=lambda: "m", freer=noop_free,
                       residency_policy=ResidencyPolicy.UNPINNED)
    ModelManager({"drama3": unit}, 120, coordinator=coord).ensure("drama3")
    coord.acquire_lease("drama3", owner_id="histo:gettysburg", ttl_seconds=60)
    with pytest.raises(ActiveConsumerLeaseError):
        coord.on_evict_request("drama3")
