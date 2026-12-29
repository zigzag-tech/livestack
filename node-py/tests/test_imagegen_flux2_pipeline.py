"""The FLUX.2 runtime against the REAL VideoX-Fun control pipeline and transformer, on the CPU, with a
tiny randomly initialised model: what a fake pipeline cannot show, that a reference image and a depth guide
are used in the same call. Needs the pinned VideoX-Fun tree: VIDEOX_FUN_ROOT=<checkout> (skipped without)."""
import base64
import hashlib
import io
import os
import sys
from unittest.mock import MagicMock

import pytest

torch = pytest.importorskip("torch")
from PIL import Image, ImageDraw  # noqa: E402

from livestack_node.imagegen import flux2  # noqa: E402
from livestack_node.imagegen.runtime import DepthConfigurationError, GrantedCardsTooSmall  # noqa: E402


class Block(torch.nn.Module):
    def __init__(self, seen, fail=False):
        super().__init__()
        self.lin, self.seen, self.fail = torch.nn.Linear(8, 8), seen, fail
        self.register_buffer("bias2", torch.ones(8))

    def forward(self, x):
        self.seen.append(id(self.lin.weight))
        if self.fail:
            raise RuntimeError("out of memory")
        return self.lin(x) + self.bias2


class Net(torch.nn.Module):
    def __init__(self, seen, blocks=4):
        super().__init__()
        self.embed = torch.nn.Linear(8, 8)
        self.blocks = torch.nn.ModuleList(Block(seen) for _ in range(blocks))

    def forward(self, x):
        x = self.embed(x)
        for block in self.blocks:
            x = block(x)
        return x


ONE = 8 * 8 * 4 + 8 * 4 + 8 * 4      # a Block's bytes
REST = 8 * 8 * 4 + 8 * 4             # what is not a block


def test_blocks_beyond_the_grant_stay_in_host_ram_and_the_result_is_the_same():
    seen = []
    net = Net(seen)
    x = torch.randn(2, 8)
    expected = net(x)
    seen.clear()
    placed = flux2.spill_to_host(net, ["Block"], "cpu:0", REST + 3 * ONE, 0, 2 * ONE)
    assert placed == {"": "cpu:0", "blocks.0": "cpu:0", "blocks.1": "cpu:0", "blocks.2": "cpu", "blocks.3": "cpu"}
    before = [block.lin.weight for block in net.blocks]
    assert torch.equal(net(x), expected) and torch.equal(net(x), expected)
    # A streamed block ran on a copy, and its host tensors are back afterwards.
    assert [block.lin.weight is w for block, w in zip(net.blocks, before)] == [True] * 4
    assert seen[0] == id(before[0]) and seen[2] != id(before[2])


def test_a_failed_forward_leaves_no_weights_on_the_card():
    block = Block([], fail=True)
    weight = block.lin.weight
    flux2.stream_from_host(block, "cpu:0")
    with pytest.raises(RuntimeError, match="out of memory"):
        block(torch.ones(1, 8))
    assert block.lin.weight is weight


def test_a_grant_without_a_streaming_slot_says_what_it_needs():
    with pytest.raises(GrantedCardsTooSmall) as refused:
        flux2.spill_to_host(Net([]), ["Block"], "cpu:0", REST + ONE - 1, 100, 10 * ONE)
    assert refused.value.needs == {"vram_bytes": REST + ONE + 100}


def test_host_ram_is_bounded_by_the_config():
    with pytest.raises(DepthConfigurationError, match="host_ram_gib"):
        flux2.spill_to_host(Net([]), ["Block"], "cpu:0", REST + ONE, 0, 3 * ONE)


def test_torchao_int8_weights_stream_and_come_back():
    quantization = pytest.importorskip("torchao.quantization")
    net = Net([])
    quantization.quantize_(net, quantization.Int8WeightOnlyConfig())
    x = torch.randn(2, 8)
    expected = net(x)
    held = flux2.held_bytes(net)
    placed = flux2.spill_to_host(net, ["Block"], "cpu:0", held, 0, held)
    assert "cpu" in placed.values()
    assert torch.equal(net(x), expected) and torch.equal(net(x), expected)


def _png(image):
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    data = stream.getvalue()
    return {"media_type": "image/png", "b64_json": base64.b64encode(data).decode(),
            "sha256": hashlib.sha256(data).hexdigest()}


def _gradient(size, flip=False):
    image = Image.linear_gradient("L").resize(size)
    return (image.transpose(Image.Transpose.FLIP_TOP_BOTTOM) if flip else image).convert("RGB")


def _scene(colour, size):
    image = Image.new("RGB", size, "white")
    ImageDraw.Draw(image).ellipse((8, 8, size[0] - 8, size[1] - 8), fill=colour)
    return image


@pytest.fixture(scope="module")
def runtime():
    root = os.environ.get("VIDEOX_FUN_ROOT")
    if not root:
        pytest.skip("VIDEOX_FUN_ROOT names no VideoX-Fun checkout")
    sys.path.insert(0, root)
    from diffusers import FlowMatchEulerDiscreteScheduler
    with pytest.MonkeyPatch.context() as patch:
        if not torch.cuda.is_available():       # an unrelated model's Triton kernels want a GPU at import
            patch.setitem(sys.modules, "triton", MagicMock())
            patch.setitem(sys.modules, "triton.language", MagicMock())
        from videox_fun.models import AutoencoderKLFlux2, Flux2ControlTransformer2DModel
        from videox_fun.pipeline import Flux2ControlPipeline

    torch.manual_seed(0)
    vae = AutoencoderKLFlux2(block_out_channels=(8, 8, 8, 8), layers_per_block=1, norm_num_groups=4,
                             latent_channels=32, sample_size=64).eval()
    transformer = Flux2ControlTransformer2DModel(
        control_layers=[0, 1], control_in_dim=260, in_channels=128, num_layers=2, num_single_layers=2,
        attention_head_dim=32, num_attention_heads=2, joint_attention_dim=24, axes_dims_rope=(8, 8, 8, 8)).eval()
    for block in transformer.control_transformer_blocks:       # zero-initialised: they would add nothing
        torch.nn.init.normal_(block.after_proj.weight, std=0.5)
        if hasattr(block, "before_proj"):
            torch.nn.init.normal_(block.before_proj.weight, std=0.5)

    class Text(torch.nn.Module):
        dtype, device = torch.float32, torch.device("cpu")

    pipe = Flux2ControlPipeline.__new__(Flux2ControlPipeline)
    register = Flux2ControlPipeline.register_modules
    pipe.register_modules = lambda **parts: register(pipe, **parts)
    pipe.__init__(vae=vae, tokenizer=None, text_encoder=Text(), transformer=transformer,
                  scheduler=FlowMatchEulerDiscreteScheduler())
    pipe.set_progress_bar_config(disable=True)
    encode, embeds = pipe.encode_prompt, torch.randn(1, 6, 24)
    pipe.encode_prompt = lambda prompt=None, prompt_embeds=None, **options: (
        (embeds, None) if prompt_embeds is None else encode(prompt=None, prompt_embeds=prompt_embeds, **options))

    built = object.__new__(flux2.Flux2ImageRuntime)
    built.torch, built.pipe, built.steps = torch, pipe, 2
    built.device = built.encode_device = torch.device("cpu")
    built.gpu_devices, built.offload, built.offload_map = [], {}, {}
    built.quantization, built.quantization_backend, built.placement = "none", "none", "offloaded"
    built.text_encoder_label, built.negative_prompt, built.guidance_scale = "test", "", 4.0
    built.depth_guide = {"model": "m", "revision": "r", "config_sha256": "c"}
    yield built
    sys.path.remove(root)                   # another test expects this tree to be absent
    for name in [name for name in sys.modules if name.split(".")[0] == "videox_fun"]:
        del sys.modules[name]


@pytest.fixture
def paint(runtime, monkeypatch):
    monkeypatch.setattr(flux2, "free_cuda", lambda: None)
    monkeypatch.setattr(flux2, "validate_image", lambda image: None)    # random weights may paint flat grey
    for name in ("reset_peak_memory_stats", "max_memory_allocated", "max_memory_reserved"):
        monkeypatch.setattr(torch.cuda, name, lambda *a: 0)
    # The pipeline casts to bf16 embeddings; the tiny model stays in float32 for exact CPU arithmetic.
    monkeypatch.setattr(torch, "bfloat16", torch.float32)

    def run(references=None, guide=_gradient((64, 96)), seed=7):
        request = {"prompt": "x", "width": 64, "height": 96, "seed": seed, "harmony_requires": {}}
        if guide is not None:
            request.update(control_image=_png(guide), controlnet_conditioning_scale=0.8)
        if references is not None:
            request["reference_images"] = [_png(image) for image in references]
        image, metrics = runtime.generate(request)
        return image.tobytes(), metrics, request
    return run


def test_a_reference_and_a_depth_guide_both_shape_the_same_picture(paint):
    red, blue = _scene("red", (64, 64)), _scene("blue", (96, 64))
    plain, metrics, _ = paint()
    assert paint()[0] == plain and "reference_images" not in metrics       # deterministic, and unchanged
    with_red, metrics, request = paint([red])
    assert metrics["reference_images"] == {
        "image_sha256": [request["reference_images"][0]["sha256"]], "sizes": [[64, 64]]}
    assert metrics["depth_guide"]["image_sha256"] == request["control_image"]["sha256"]
    assert with_red != plain                                                # the reference is used
    assert paint([blue])[0] != with_red                                     # and it is that reference
    assert paint([red], guide=_gradient((64, 96), flip=True))[0] != with_red    # the guide still is too
    both = paint([red, blue])[0]
    assert both not in (with_red, plain) and paint([blue, red])[0] != both


def test_references_work_without_a_depth_guide(paint):
    assert paint([_scene("red", (64, 64))], guide=None)[0] != paint(guide=None)[0]


def test_the_real_transformer_paints_the_same_with_blocks_in_host_ram(paint, runtime):
    references = [_scene("red", (64, 64))]
    expected = paint(references)[0]
    transformer = runtime.pipe.transformer
    blocks = [m for m in transformer.modules() if type(m).__name__ in flux2.SPILL_BLOCKS]
    assert len(blocks) == 2 + 2 + 2
    slot = max(flux2.held_bytes(m) for m in blocks)
    rest = flux2.held_bytes(transformer) - sum(flux2.held_bytes(m) for m in blocks)
    placed = flux2.spill_to_host(transformer, flux2.SPILL_BLOCKS, torch.device("cpu", 0), rest + slot, 0, 10**9)
    assert list(placed.values()).count("cpu") == 6
    assert paint(references)[0] == expected
