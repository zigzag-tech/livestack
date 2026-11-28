"""`offload.strategy=granted`: the transformer goes on the cards Harmony granted and
nowhere else, sized from the grant, and the text encoder runs on the GPU."""
import json

import pytest

from livestack_node.imagegen.runtime import (DepthConfigurationError, GIB, granted_memory,
                                             validate_offload)


def env(ids, budgets):
    return {"LIVESTACK_DEVICE_IDS": json.dumps(ids), "LIVESTACK_DEVICE_BUDGETS": json.dumps(budgets)}


def test_the_grant_sizes_each_card_minus_its_margin_and_nothing_goes_to_cpu():
    memory = granted_memory({"strategy": "granted"}, env(
        ["t/a", "t/b"], {"t/a": {"vram_bytes": 24 * GIB}, "t/b": {"vram_bytes": 23 * GIB}}))
    assert memory == {0: 20 * GIB, 1: 22 * GIB}
    assert "cpu" not in memory


def test_a_worker_started_without_a_grant_refuses():
    with pytest.raises(DepthConfigurationError, match="granted"):
        granted_memory({"strategy": "granted"}, {})


def test_a_granted_card_with_no_room_refuses():
    with pytest.raises(DepthConfigurationError, match="no room"):
        granted_memory({"strategy": "granted"}, env(["t/a"], {"t/a": {"vram_bytes": 3 * GIB}}))


def test_granted_takes_no_hand_written_card_sizes():
    assert validate_offload({"strategy": "granted"}) == {"strategy": "granted"}
    with pytest.raises(DepthConfigurationError):
        validate_offload({"strategy": "granted", "transformer_gib": {"0": 16}})
    with pytest.raises(DepthConfigurationError):
        validate_offload({"strategy": "granted", "cpu_gib": 48})


def test_streaming_runs_each_block_on_the_device_and_keeps_weights_on_the_host():
    torch = pytest.importorskip("torch")
    from livestack_node.imagegen.flux2 import stream_through
    seen = []

    class Block(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.lin = torch.nn.Linear(4, 4)

        def forward(self, x):
            seen.append(self.lin.weight.device.type)
            return self.lin(x)

    model = torch.nn.Sequential(Block(), Block())
    # "meta" stands in for a GPU: the hooks must move each block there for its forward.
    moves = []
    original = torch.nn.Module.to

    def to(self, *a, **k):
        moves.append(str(a[0]) if a else str(k))
        return original(self, *a, **k)

    torch.nn.Module.to = to
    try:
        stream_through(model, torch.device("cpu"), max_bytes=100)
        model(torch.zeros(1, 4))
    finally:
        torch.nn.Module.to = original
    assert seen == ["cpu", "cpu"]
    assert moves.count("cpu") >= 4          # each block moved in, then back out


def test_a_grant_on_any_candidate_card_resolves_to_the_node_that_starts_there():
    from livestack_node.imagegen.contract import resolve_worker
    unit = {"kind": "flux", "attributes": {"class": "imagegen", "placement": "gpu"}}
    view = {"hosts": {"t": {"nodes": [{"peer": "p", "state": "fresh", "device_id": "t/a",
                                       "device_candidates": ["t/a", "t/b"], "units": [unit]}]}}}
    grant = {"granted": True, "device_id": "t/b", "kind": "flux"}
    assert resolve_worker(view, grant, {"placement": "gpu"})["peer"] == "p"
