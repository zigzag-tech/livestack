"""`offload.strategy=granted`: the transformer goes on the cards YakGrid granted and
nowhere else, sized from the grant, and the text encoder runs on the GPU."""
import json

import pytest

from livestack_node.imagegen.runtime import (DepthConfigurationError, GIB, granted_memory,
                                             placement, validate_offload)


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


def test_keeping_blocks_in_host_ram_is_explicit_and_is_not_called_gpu_placement():
    offload = validate_offload({"strategy": "granted", "host_ram_gib": 40, "card_gib": 13})
    assert placement(offload) == "offloaded" and placement({"strategy": "granted"}) == "gpu"
    assert placement({"strategy": "auto"}) == "offloaded"
    for bad in (0, True, "40"):
        with pytest.raises(DepthConfigurationError, match="host_ram_gib"):
            validate_offload({"strategy": "granted", "host_ram_gib": bad, "card_gib": 13})
    for half in ({"host_ram_gib": 40}, {"card_gib": 13}):
        with pytest.raises(DepthConfigurationError, match="go together"):
            validate_offload({"strategy": "granted", **half})
    with pytest.raises(DepthConfigurationError, match="must exceed"):
        validate_offload({"strategy": "granted", "host_ram_gib": 40, "card_gib": 4})


def test_a_streaming_unit_takes_its_own_share_of_an_empty_card_not_all_of_it():
    def room(free_gib, **offload):
        return granted_memory({"strategy": "granted", "primary_margin_gib": 5, **offload}, {
            "LIVESTACK_DEVICE_IDS": '["a"]',
            "LIVESTACK_DEVICE_BUDGETS": '{"a": {"vram_bytes": %d}}' % (free_gib * 2**30)})
    assert room(31) == {0: 26 * 2**30}                                          # unchanged
    assert room(31, host_ram_gib=40, card_gib=13) == {0: 8 * 2**30}
    assert room(12, host_ram_gib=40, card_gib=13) == {0: 7 * 2**30}


def test_streaming_runs_each_block_on_the_device_and_keeps_weights_on_the_host():
    torch = pytest.importorskip("torch")
    if not torch.cuda.is_available():
        pytest.skip("needs a GPU to stream onto")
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
    reference = model(torch.ones(1, 4))
    stream_through(model, torch.device("cuda:0"), max_bytes=100)
    out = model(torch.ones(1, 4, device="cuda:0"))
    assert seen[-2:] == ["cuda", "cuda"]
    assert {p.device.type for p in model.parameters()} == {"cpu"}
    assert torch.allclose(out.cpu(), reference)

def test_a_grant_on_any_candidate_card_resolves_to_the_node_that_starts_there():
    from livestack_node.imagegen.contract import resolve_worker
    unit = {"kind": "flux", "attributes": {"class": "imagegen", "placement": "gpu"}}
    view = {"hosts": {"t": {"nodes": [{"peer": "p", "state": "fresh", "device_id": "t/a",
                                       "device_candidates": ["t/a", "t/b"], "units": [unit]}]}}}
    grant = {"granted": True, "device_id": "t/b", "kind": "flux"}
    assert resolve_worker(view, grant, {"placement": "gpu"})["peer"] == "p"


def test_the_flux2_runtime_accepts_a_granted_offload():
    # The constructor once took only `auto`, so the placement=gpu unit could never load. Past the
    # strategy check it imports the pinned VideoX-Fun tree, absent here.
    from livestack_node.imagegen.flux2 import Flux2ImageRuntime
    with pytest.raises(ImportError):
        Flux2ImageRuntime("/nonexistent", "black-forest-labs/FLUX.2-dev", steps=1,
                          unit="flux_2_dev_depth_int8", depth_guide={}, offload={"strategy": "granted"},
                          videox_fun_root="/nonexistent")


def test_a_quantized_weight_is_sized_by_what_it_stores_not_its_logical_dtype():
    # torchao's int8 weight reports bf16; accelerate counted the INT8 FLUX.2 transformer at 67.7 GiB.
    torch = pytest.importorskip("torch")
    from livestack_node.imagegen.flux2 import stored_bytes

    class Int8Weight:                      # what torchao's AffineQuantizedTensor looks like to it
        def __init__(self, rows, cols):
            self.data = torch.zeros(rows, cols, dtype=torch.int8)
            self.scale = torch.zeros(rows, dtype=torch.bfloat16)

        def __tensor_flatten__(self):
            return ["data", "scale"], None

    assert stored_bytes(Int8Weight(256, 256)) == 256 * 256 + 256 * 2
    assert stored_bytes(torch.zeros(4, 4, dtype=torch.bfloat16)) == 32
