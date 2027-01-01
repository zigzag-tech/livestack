"""FLUX.2 Fun Union runtime with INT8 transformer and configured offload: depth-guided generation, and inpainting
(an image and a mask, `task=inpaint`; outpainting is the same with blank canvas under the mask) with the same controller."""
from __future__ import annotations

import gc
import json
import os
import tempfile
import time
from pathlib import Path

from ..freeing import free_cuda
from .runtime import (DepthConfigurationError, FLUX2_IMAGE_MODEL, GIB, GrantedCardsTooSmall,
                      _decode_control_image, _granted_margin, granted_memory, granted_need,
                      placement, stop_when, validate_depth_variant, validate_image)


def stored_bytes(tensor) -> int:
    """Bytes a tensor occupies. A tensor subclass (torchao's int8 weights) reports its logical dtype,
    bf16, and accelerate sizes it by that: the INT8 FLUX.2 transformer counted as 67.7 GiB, twice
    what it holds, so a placement=gpu grant of two 24 GB cards looked 30 GiB short (2026-11-29)."""
    if hasattr(tensor, "__tensor_flatten__"):
        names, _ = tensor.__tensor_flatten__()
        return sum(stored_bytes(getattr(tensor, name)) for name in names)
    return tensor.numel() * tensor.element_size()


def held_bytes(module) -> int:
    return sum(stored_bytes(t) for t in [*module.parameters(), *module.buffers()])


def move_tensors(module, target, skip=()) -> None:
    """Put every tensor of ``module`` on ``target``, except in the submodules in ``skip``.
    Tensor by tensor, not `Module.to`: its in-place swap asks torchao's int8 weights for
    `_has_compatible_shallow_copy_type`, which they do not implement (2026-11-29)."""
    import torch
    if any(module is other for other in skip):
        return
    for name, param in list(module._parameters.items()):
        if param is not None:
            module._parameters[name] = torch.nn.Parameter(param.data.to(target), requires_grad=False)
    for name, buf in list(module._buffers.items()):
        if buf is not None:
            module._buffers[name] = buf.to(target)
    for child in module.children():
        move_tensors(child, target, skip)


#: What `spill_to_host` may keep in host RAM: every block of the transformer. Its double blocks are
#: `BaseFlux2TransformerBlock`, which the two-card split's no-split list does not name.
SPILL_BLOCKS = ("Flux2SingleTransformerBlock", "BaseFlux2TransformerBlock", "Flux2ControlTransformerBlock")


def stream_from_host(block, device) -> None:
    """Keep ``block``'s weights in host RAM and copy them to ``device`` for each forward. The host
    tensors stay where they are and are put back afterwards (nothing is copied back), and also when
    the forward raises, so a failed step leaves no weights on the card."""
    host = []

    def load(_module, _args):
        host.extend((sub, dict(sub._parameters), dict(sub._buffers)) for sub in block.modules())
        move_tensors(block, device)

    def restore(_module, _args, output):
        for sub, parameters, buffers in host:
            sub._parameters.update(parameters)
            sub._buffers.update(buffers)
        host.clear()
        return output

    block.register_forward_pre_hook(load)
    block.register_forward_hook(restore, always_call=True)


def spill_to_host(transformer, block_classes, device, room: int, margin: int, host_room: int) -> dict:
    """Fit ``transformer`` on one granted card that cannot hold it: everything but the blocks, plus as
    many blocks as ``room`` takes beside one streaming slot, stays on ``device``; the other blocks stay
    in host RAM (at most ``host_room`` bytes) and stream through the slot. Returns the device map."""
    blocks = {name: module for name, module in transformer.named_modules()
              if type(module).__name__ in block_classes}
    sizes = {name: held_bytes(module) for name, module in blocks.items()}
    slot = max(sizes.values())
    rest = held_bytes(transformer) - sum(sizes.values())
    free = room - rest - slot
    if free < 0:
        needs = rest + slot + margin
        raise GrantedCardsTooSmall(
            f"the granted card has no room to stream FLUX.2 blocks through: it needs {needs} bytes",
            {"vram_bytes": needs})
    device_map = {"": device}
    for name, size in sizes.items():
        if size <= free:
            free -= size
            device_map[name] = device
        else:
            device_map[name] = "cpu"
    spilled = [blocks[name] for name, where in device_map.items() if where == "cpu"]
    spilled_bytes = sum(sizes[name] for name, where in device_map.items() if where == "cpu")
    if spilled_bytes > host_room:
        raise DepthConfigurationError(
            f"FLUX.2 would keep {spilled_bytes / GIB:.2f} GiB in host RAM; offload.host_ram_gib allows "
            f"{host_room / GIB:.2f}")
    move_tensors(transformer, device, skip=spilled)
    for block in spilled:
        stream_from_host(block, device)
    # Accelerate's dispatch hooks move a model's inputs to its card; without them, do that here.
    from accelerate.utils import send_to_device
    transformer.register_forward_pre_hook(
        lambda _module, args, kwargs: (send_to_device(args, device), send_to_device(kwargs, device)),
        with_kwargs=True)
    return device_map


def stream_through(module, device, max_bytes: int = 2 << 30) -> None:
    """Run ``module`` on ``device`` while its weights stay in host RAM: each block
    small enough to move (`max_bytes`) is copied to the device just before its
    forward and back just after. For a model that runs ONE forward per request,
    FLUX.2's 24B text encoder, that costs one PCIe pass over the weights (seconds)
    instead of the forward on a few CPU threads (about 18 minutes on node-a,
    2026-11-28), and it needs only one block of device memory, so it fits beside
    a transformer that fills the cards."""
    def size(m):
        return sum(stored_bytes(p) for p in m.parameters())

    def to_device(mod, _args):
        move_tensors(mod, device)

    def to_host(mod, _args, output):
        move_tensors(mod, "cpu")
        return output

    def visit(m):
        children = list(m.children())
        if size(m) <= max_bytes or not children:
            m.register_forward_pre_hook(to_device)
            m.register_forward_hook(to_host)
            return
        # Weights a big container owns itself (not through a child) are used by its
        # own forward; they are small, so they simply live on the device.
        for name, param in list(m.named_parameters(recurse=False)):
            param.data = param.data.to(device)
        for name, buf in list(m.named_buffers(recurse=False)):
            m._buffers[name] = buf.to(device)
        for child in children:
            visit(child)

    visit(module)


def offload_scratch_dir() -> str | None:
    """Where accelerate spills offloaded blocks. `LIVESTACK_OFFLOAD_DIR` names it; unset means the
    system temp dir. It must never be another worker's workspace: a workload workspace is a bounded
    loop mount owned by the authority, and a path hard-wired to one (node-a-e2e) kept a retired
    slot's filesystem alive and invited model downloads into it (a second 166 GB FLUX.2-dev copy)."""
    path = os.environ.get("LIVESTACK_OFFLOAD_DIR") or None
    if path:
        os.makedirs(path, exist_ok=True)
    return path


class Flux2ImageRuntime:
    def __init__(self, snapshot: str, model: str, *, steps: int, threads: int = 8,
                 quantization: str = "int8", quantization_backend: str = "bitsandbytes",
                 unit: str | None = None,
                 depth_guide: dict | None = None, guidance_scale: float = 4.0,
                 negative_prompt: str = "", offload: dict | None = None,
                 videox_fun_root: str | None = None, **_unused):
        if model != FLUX2_IMAGE_MODEL or not isinstance(depth_guide, dict):
            raise DepthConfigurationError("FLUX.2 requires its base model and depth_guide configuration")
        validate_depth_variant(model, unit, quantization)
        if not videox_fun_root:
            raise DepthConfigurationError("FLUX.2 requires a pinned videox_fun_root")
        # `auto`: the configured per-card split, spilling to CPU; `granted`: the cards YakGrid granted, nothing
        # off the GPU (see below). Rejecting `granted` here left the placement=gpu unit unloadable (2026-11-29).
        if not isinstance(offload, dict) or offload.get("strategy") not in ("auto", "granted"):
            raise DepthConfigurationError("FLUX.2 requires automatic or granted device offload")
        import sys
        sys.path.insert(0, videox_fun_root)
        import torch
        from accelerate import dispatch_model, infer_auto_device_map
        from accelerate.utils import send_to_device
        from diffusers import FlowMatchEulerDiscreteScheduler
        from safetensors.torch import load_file
        from videox_fun.models import (AutoencoderKLFlux2, Flux2ControlTransformer2DModel,
                                       Mistral3ForConditionalGeneration, PixtralProcessor)
        from videox_fun.pipeline import Flux2ControlPipeline
        if quantization_backend == "bitsandbytes":
            from diffusers import BitsAndBytesConfig
            from transformers import BitsAndBytesConfig as TransformersBitsAndBytesConfig
            transformer_quantization = BitsAndBytesConfig(
                load_in_8bit=True, llm_int8_enable_fp32_cpu_offload=True)
            text_quantization = TransformersBitsAndBytesConfig(
                load_in_8bit=True, llm_int8_enable_fp32_cpu_offload=True)
        elif quantization_backend == "torchao":
            from diffusers import TorchAoConfig
            from torchao.quantization import Int8WeightOnlyConfig
            from transformers import TorchAoConfig as TransformersTorchAoConfig
            transformer_quantization = TorchAoConfig(Int8WeightOnlyConfig())
            text_quantization = TransformersTorchAoConfig(Int8WeightOnlyConfig())
        else:
            raise DepthConfigurationError("FLUX.2 quantization_backend must be bitsandbytes or torchao")
        torch.set_num_threads(threads)
        self.torch, self.model, self.steps = torch, model, steps
        self.depth_guide = depth_guide
        self.guidance_scale = guidance_scale
        self.negative_prompt = negative_prompt
        self.quantization = quantization
        self.quantization_backend = quantization_backend
        self.device = int(offload.get("controlnet_device", 0))
        transformer = Flux2ControlTransformer2DModel.from_pretrained(
            snapshot, subfolder="transformer", low_cpu_mem_usage=True,
            torch_dtype=torch.bfloat16,
            transformer_additional_kwargs={"control_layers": [0, 2, 4, 6], "control_in_dim": 260},
            quantization_config=transformer_quantization)
        control_state = load_file(str(Path(depth_guide["snapshot"]) / "diffusion_pytorch_model.safetensors"))
        if quantization_backend == "torchao":
            # torchao quantized the controller's freshly initialised Linears with the rest, and an int8
            # weight cannot be copied into: assign the controller's bf16 weights, then quantize them the
            # same way, so the controller is INT8 like the transformer it extends.
            control_state = {key: value.to(torch.bfloat16) for key, value in control_state.items()}
            missing, unexpected = transformer.load_state_dict(control_state, strict=False, assign=True)
            from torchao.quantization import quantize_
            control_linears = {key.rsplit(".", 1)[0] for key in control_state if key.endswith(".weight")}
            quantize_(transformer, Int8WeightOnlyConfig(),
                      filter_fn=lambda module, name: isinstance(module, torch.nn.Linear) and name in control_linears)
        else:
            missing, unexpected = transformer.load_state_dict(control_state, strict=False)
        if unexpected:
            raise DepthConfigurationError(f"FLUX.2 controller has unexpected keys: {unexpected[:8]}")
        missing_control = [key for key in missing if key.startswith("control_")
                           or ".before_proj" in key or ".after_proj" in key]
        if missing_control:
            raise DepthConfigurationError(f"FLUX.2 controller keys are missing: {missing_control[:8]}")
        meta = [name for name, value in transformer.named_parameters() if value.is_meta]
        meta += [name for name, value in transformer.named_buffers() if value.is_meta]
        if meta:
            raise DepthConfigurationError(f"FLUX.2 tensors were not materialized: {meta[:8]}")
        # `granted`: the cards YakGrid chose and what it left free on each, and
        # NOTHING on CPU or disk (placement=gpu), unless `host_ram_gib` lets the blocks that do not
        # fit one card wait in host RAM. Otherwise the configured split.
        self.granted = offload.get("strategy") == "granted"
        self.placement = placement(offload)
        spill = "host_ram_gib" in offload
        if self.granted:
            max_memory = granted_memory(offload)
            # accelerate sizes modules by logical dtype; scale each card's room by the same factor
            # so the map it draws fits what the weights really occupy.
            from accelerate.utils import compute_module_sizes
            counted = compute_module_sizes(transformer)[""]
            held = sum(stored_bytes(t) for t in list(transformer.parameters()) + list(transformer.buffers()))
            overcount = max(1.0, counted / held)
            map_memory = {device: int(room * overcount) for device, room in max_memory.items()}
        else:
            budgets = offload.get("transformer_gib")
            max_memory = {int(device): f"{value}GiB" for device, value in budgets.items()}
            max_memory["cpu"] = f"{offload.get('cpu_gib', 48)}GiB"
            map_memory = max_memory
        no_split = ["Flux2SingleTransformerBlock", "Flux2TransformerBlock",
                    "Flux2ControlTransformerBlock"]
        if spill:
            if len(max_memory) != 1:
                raise DepthConfigurationError("offload.host_ram_gib is for a grant of one card")
            device_map = spill_to_host(transformer, SPILL_BLOCKS, self.device, max_memory[self.device],
                                       _granted_margin(offload, 0), int(offload["host_ram_gib"] * GIB))
        else:
            device_map = infer_auto_device_map(
                transformer, max_memory=map_memory, no_split_module_classes=no_split)
        for prefix in ("transformer_blocks", "control_transformer_blocks"):
            if prefix in device_map:
                device = device_map.pop(prefix)
                for name, _child in transformer.get_submodule(prefix).named_children():
                    device_map[f"{prefix}.{name}"] = device
        if self.granted and not spill:
            elsewhere = sorted({name for name, device in device_map.items()
                                if not isinstance(device, int)})
            if elsewhere:
                # accelerate adds "cpu"/"disk" by itself when the weights do not fit;
                # a placement=gpu unit must not quietly become a 75-minute one.
                # It says what it needs, so YakGrid grants that next time.
                block = max((sum(stored_bytes(t) for t in list(m.parameters()) + list(m.buffers()))
                             for m in transformer.modules() if type(m).__name__ in no_split),
                            default=0)
                needs = granted_need(offload, held, block, len(max_memory))
                raise GrantedCardsTooSmall(
                    f"placement=gpu refused: {len(elsewhere)} modules do not fit the granted "
                    f"cards {max_memory}; the transformer holds {held / 2**30:.2f} GiB "
                    f"(first: {elsewhere[:4]}); it needs {needs} bytes on {len(max_memory)} cards",
                    {"vram_bytes": needs})
        self.gpu_devices = sorted({device for device in device_map.values()
                                   if isinstance(device, int)})
        if self.device not in device_map.values():
            raise DepthConfigurationError("FLUX.2 INT8 transformer has no GPU-resident blocks")
        self._offload_tmp = tempfile.TemporaryDirectory(
            prefix="flux2-offload-", dir=offload_scratch_dir())
        if not spill:
            dispatch_model(transformer, device_map, offload_dir=self._offload_tmp.name)
        workspaces = [device for device in self.gpu_devices if device != self.device]
        if workspaces:
            def align_on(device):
                def align_workspace(_module, args, kwargs):
                    return send_to_device(args, device), send_to_device(kwargs, device)
                return align_workspace
            double_blocks = [(name, module) for name, module in transformer.named_modules()
                             if name.startswith("transformer_blocks.") and name.count(".") == 1]
            for name, module in double_blocks:
                devices = {device for key, device in device_map.items()
                           if (key == name or key.startswith(name + ".")) and isinstance(device, int)}
                workspace = devices.pop() if len(devices) == 1 else self.device
                for _child_name, child in module.named_modules():
                    if hasattr(child, "_hf_hook"):
                        child._hf_hook.execution_device = workspace
                module.register_forward_pre_hook(align_on(workspace), with_kwargs=True)
            cpu_blocks = [(name, module) for name, module in transformer.named_modules()
                          if name and device_map.get(name) == "cpu" and hasattr(module, "_hf_hook")
                          and not name.startswith("transformer_blocks.")]
            for index, (name, module) in enumerate(cpu_blocks):
                workspace = (self.device if name.startswith((
                                 "control_transformer_blocks.", "control_img_in"))
                             or name in {"norm_out", "proj_out"}
                             else self.gpu_devices[index % len(self.gpu_devices)])
                for _child_name, child in module.named_modules():
                    if hasattr(child, "_hf_hook"):
                        child._hf_hook.execution_device = workspace
                module.register_forward_pre_hook(align_on(workspace), with_kwargs=True)
            def return_to_primary(_module, _inputs, output):
                if isinstance(output, tuple):
                    return (output[0].to(self.device), *output[1:])
                output.sample = output.sample.to(self.device)
                return output
            transformer.register_forward_hook(return_to_primary)
        if offload.get("trace_memory"):
            def trace(name):
                def log(*_args):
                    print(json.dumps({"event": "flux2_memory", "module": name,
                                      "allocated": {device: torch.cuda.memory_allocated(device)
                                                    for device in self.gpu_devices}}), flush=True)
                    handle.remove()
                handle = transformer.get_submodule(name).register_forward_hook(log)
            for name in device_map:
                if name.startswith(("single_transformer_blocks.", "transformer_blocks.",
                                    "control_transformer_blocks.")) and name.count(".") == 1:
                    trace(name)
        self.offload_map = {"transformer": device_map, "controlnet": "integrated"}
        print(json.dumps({"event": "image_offload_map", **self.offload_map}, default=str), flush=True)
        vae = AutoencoderKLFlux2.from_pretrained(snapshot, subfolder="vae").to(torch.bfloat16).to(self.device)
        tokenizer = PixtralProcessor.from_pretrained(snapshot, subfolder="tokenizer")
        text_encoder = Mistral3ForConditionalGeneration.from_pretrained(
            snapshot, subfolder="text_encoder", torch_dtype=torch.bfloat16,
            quantization_config=text_quantization,
            device_map={"": "cpu"}, low_cpu_mem_usage=True)
        # Where prompts are encoded: on the primary card with the weights streamed
        # from RAM (`stream_through`), or on the CPU for a configured offload.
        self.encode_device = torch.device("cuda", self.device) if self.granted else torch.device("cpu")
        self.text_encoder_label = "GPU INT8, streamed from RAM" if self.granted else "CPU INT8"
        if self.granted:
            stream_through(text_encoder, self.encode_device)
        scheduler = FlowMatchEulerDiscreteScheduler.from_pretrained(snapshot, subfolder="scheduler")
        self.pipe = Flux2ControlPipeline(
            vae=vae, tokenizer=tokenizer, text_encoder=text_encoder,
            transformer=transformer, scheduler=scheduler)
        self.offload = offload

    # The Fun Union controller's weight on the supplied image when inpainting (VideoX-Fun's own inpaint example).
    INPAINT_CONTEXT_SCALE = 0.75

    def _inpaint(self, request: dict, cancel=None):
        """Repaints the white area of `mask_image` in `init_image` (both already validated by the contract), as
        VideoX-Fun's examples/flux2_fun/predict_i2i_inpaint.py does: the image as RGB in 0..1, the mask as one channel."""
        import base64
        import hashlib
        import io
        import numpy as np
        from PIL import Image
        torch = self.torch
        def tensor(field, channels):
            raw = base64.b64decode(request[field]["b64_json"])
            with Image.open(io.BytesIO(raw)) as picture:
                array = np.asarray(picture.convert("RGB"), dtype=np.float32) / 255.0
            return torch.from_numpy(array).permute(2, 0, 1)[:channels].unsqueeze(0), hashlib.sha256(raw).hexdigest()
        image, image_sha256 = tensor("init_image", 3)
        mask, mask_sha256 = tensor("mask_image", 1)
        started = time.monotonic()
        torch.cuda.reset_peak_memory_stats()
        with torch.inference_mode():
            embeds, _ = self.pipe.encode_prompt(request["prompt"], device=self.encode_device)
            encoded = time.monotonic()
            free_cuda()
            result = self.pipe(
                prompt=None, prompt_embeds=embeds.to(self.device, dtype=torch.bfloat16),
                inpaint_image=image, mask_image=mask, control_image=None,
                control_context_scale=self.INPAINT_CONTEXT_SCALE,
                width=request["width"], height=request["height"],
                num_inference_steps=self.steps, guidance_scale=self.guidance_scale,
                generator=torch.Generator(self.device).manual_seed(request["seed"]),
                **stop_when(self.pipe, cancel)).images[0]
        if result.size != (request["width"], request["height"]):
            raise RuntimeError("inpainted image dimensions do not match the request")
        validate_image(result)
        return result, {
            "steps": self.steps, "quantization": self.quantization, "quantization_backend": self.quantization_backend,
            "offload": self.offload, "offload_map": self.offload_map, "text_encoder": self.text_encoder_label,
            "placement": self.placement,
            "inpaint": {"image_sha256": image_sha256, "mask_sha256": mask_sha256,
                        "context_scale": self.INPAINT_CONTEXT_SCALE, "controlnet_model": self.depth_guide["model"],
                        "controlnet_revision": self.depth_guide["revision"]},
            "prompt_encoding_s": round(encoded - started, 3),
            "generation_s": round(time.monotonic() - encoded, 3),
            "peak_allocated_bytes": torch.cuda.max_memory_allocated(),
            "generation_settings": {"steps": self.steps, "guidance_scale": self.guidance_scale,
                                    "negative_prompt": self.negative_prompt, "text_encoder": self.text_encoder_label,
                                    "quantization_backend": self.quantization_backend},
        }

    @staticmethod
    def _references(request: dict):
        """The pictures in `reference_images` (validated by the contract) and the evidence of their use."""
        import base64
        import hashlib
        import io
        from PIL import Image
        pictures, digests = [], []
        for field in request["reference_images"]:
            raw = base64.b64decode(field["b64_json"])
            with Image.open(io.BytesIO(raw)) as picture:
                pictures.append(picture.convert("RGB"))
            digests.append(hashlib.sha256(raw).hexdigest())
        return pictures, {"image_sha256": digests, "sizes": [list(picture.size) for picture in pictures]}

    def generate(self, request: dict, cancel=None):
        if request["yakgrid_requires"].get("task") == "inpaint":
            return self._inpaint(request, cancel)
        torch = self.torch
        # Unguided text_to_image (the unit advertises it): the Fun-Union pipeline always runs its control
        # branch, so it gets a blank control at scale 0, which adds nothing to the image.
        guided = "control_image" in request
        if guided:
            guide, image_sha256 = _decode_control_image(
                request["control_image"], request["width"], request["height"])
            scale = request["controlnet_conditioning_scale"]
        else:
            from PIL import Image
            guide, image_sha256, scale = Image.new("RGB", (request["width"], request["height"])), None, 0.0
        # The pipeline's own `image` argument: each reference is VAE-encoded and its tokens join the image
        # sequence, while the depth guide steers only the output's tokens (the control context is zero over
        # the references). Without references the call is exactly what it was.
        conditioning, reference_metrics = {}, {}
        if "reference_images" in request:
            pictures, evidence = self._references(request)
            conditioning, reference_metrics = {"image": pictures}, {"reference_images": evidence}
        started = time.monotonic()
        torch.cuda.reset_peak_memory_stats()
        with torch.inference_mode():
            embeds, _ = self.pipe.encode_prompt(
                request["prompt"], device=self.encode_device)
            encoded = time.monotonic()
            free_cuda()
            image = self.pipe(
                prompt=None, prompt_embeds=embeds.to(self.device, dtype=torch.bfloat16),
                control_image=guide,
                control_context_scale=scale, **conditioning,
                width=request["width"], height=request["height"],
                num_inference_steps=self.steps, guidance_scale=self.guidance_scale,
                generator=torch.Generator(self.device).manual_seed(request["seed"]),
                **stop_when(self.pipe, cancel)).images[0]
        if image.size != (request["width"], request["height"]):
            raise RuntimeError("guided image dimensions do not match the request")
        validate_image(image)
        depth_metrics = None if not guided else {
            "image_sha256": image_sha256,
            "conditioning_scale": request["controlnet_conditioning_scale"],
            "controlnet_model": self.depth_guide["model"],
            "controlnet_revision": self.depth_guide["revision"],
            "controlnet_config_sha256": self.depth_guide["config_sha256"],
            "controlnet_quantization": "int8",
            "control_guidance_start": 0.0,
            "control_guidance_end": 1.0,
        }
        return image, {
            "steps": self.steps, "quantization": self.quantization,
            "quantization_backend": self.quantization_backend,
            "offload": self.offload, "offload_map": self.offload_map,
            "placement": self.placement,
            "text_encoder": self.text_encoder_label, "compute_dtype": "torch.bfloat16",
            "vae_dtype": str(self.pipe.vae.dtype), "depth_guide": depth_metrics,
            **reference_metrics,
            "prompt_encoding_s": round(encoded-started, 3),
            "generation_s": round(time.monotonic()-encoded, 3),
            "peak_allocated_bytes": torch.cuda.max_memory_allocated(),
            "peak_reserved_bytes": torch.cuda.max_memory_reserved(),
            "device_peaks": {f"cuda:{device}": {
                "allocated_bytes": torch.cuda.max_memory_allocated(device),
                "reserved_bytes": torch.cuda.max_memory_reserved(device),
            } for device in self.gpu_devices},
            "generation_settings": {
                "steps": self.steps, "guidance_scale": self.guidance_scale,
                "negative_prompt": self.negative_prompt, "text_encoder": self.text_encoder_label,
                "quantization_backend": self.quantization_backend,
            },
        }

    def close(self):
        self.pipe = None
        gc.collect()
        self.torch.cuda.empty_cache()
        temporary = getattr(self, "_offload_tmp", None)
        if temporary is not None:
            temporary.cleanup()
            self._offload_tmp = None
