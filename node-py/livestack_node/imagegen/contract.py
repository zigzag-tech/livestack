"""Small, bounded image request contract shared by ingress and workers."""
from __future__ import annotations

import base64
import binascii
import hashlib
import io
import math
import re

from livestack_node.planner import Unit, _unit_satisfies


MAX_CONTROL_IMAGE_BYTES = 8 * 1024 * 1024
#: Upscale input: a PNG photo, not a 1024px control image. 16 MiB covers a 4096px side.
MAX_UPSCALE_IMAGE_BYTES = 16 * 1024 * 1024
MAX_UPSCALE_SIDE = 4096
#: Output bound: the gateway and the worker both refuse more than this, so a request cannot ask a
#: 24 GB card to render a 100 MP image (8k sides and 40 MP keep a 3090's tiled pass in minutes).
MAX_UPSCALE_OUTPUT_SIDE = 8192
MAX_UPSCALE_OUTPUT_PIXELS = 40_000_000
UPSCALE_FACTORS = (2, 3, 4)
#: `reference_images`: pictures the result should take its subject, material or style from. The FLUX.2
#: pipeline appends each one's tokens to the image sequence, so every reference costs time and memory in
#: every denoising step; it shrinks one above 1 MP to 1 MP, so larger inputs buy nothing. A unit says how
#: many it is sized for (`max_reference_images`), up to this contract bound.
MAX_REFERENCE_IMAGES = 4
MAX_REFERENCE_TOTAL_BYTES = 16 * 1024 * 1024
MIN_REFERENCE_SIDE, MAX_REFERENCE_SIDE = 64, 4096
MAX_REFERENCE_ASPECT = 8
MAX_REFERENCE_TOKENS = (1024 // 16) ** 2
_REFERENCE_NEED = "max_reference_images>="
_TOKEN_NEED = "max_image_tokens>="
_SHA256 = re.compile(r"[0-9a-f]{64}")
_REVISION = re.compile(r"[0-9a-f]{40}")
_GUIDED_REQUIREMENTS = (
    "model", "revision", "controlnet_model", "controlnet_revision",
    "controlnet_config_sha256", "quantization",
)


def _decode_png(image_field, name: str = "control_image", max_bytes: int = MAX_CONTROL_IMAGE_BYTES):
    """Validate one strict-base64, SHA-256-pinned, single-frame RGB PNG; return its (width, height)."""
    if not isinstance(image_field, dict):
        raise ValueError(f"{name} must be a JSON object")
    if image_field.get("media_type") != "image/png":
        raise ValueError(f"{name}.media_type must be image/png")
    encoded = image_field.get("b64_json")
    if not isinstance(encoded, str):
        raise ValueError(f"{name}.b64_json must be a base64 string")
    if len(encoded) > 4 * ((max_bytes + 2) // 3):
        raise ValueError(f"{name} exceeds the {max_bytes // (1024 * 1024)} MiB decoded limit")
    try:
        decoded = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"{name}.b64_json must be strict base64") from exc
    if base64.b64encode(decoded).decode("ascii") != encoded:
        raise ValueError(f"{name}.b64_json must be strict base64")
    if len(decoded) > max_bytes:
        raise ValueError(f"{name} exceeds the {max_bytes // (1024 * 1024)} MiB decoded limit")
    digest = image_field.get("sha256")
    if not isinstance(digest, str) or _SHA256.fullmatch(digest) is None:
        raise ValueError(f"{name}.sha256 must be 64 lowercase hexadecimal characters")
    if hashlib.sha256(decoded).hexdigest() != digest:
        raise ValueError(f"{name} SHA-256 mismatch")

    from PIL import Image
    try:
        image = Image.open(io.BytesIO(decoded))
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise ValueError(f"{name} must be one RGB-readable PNG") from exc
    with image:
        if image.format != "PNG" or getattr(image, "n_frames", 1) != 1:
            raise ValueError(f"{name} must contain exactly one PNG image")
        size = image.size
        try:
            image.load()
            with image.convert("RGB") as rgb:
                rgb.load()
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
            raise ValueError(f"{name} must be one RGB-readable PNG") from exc
    return size


def _validate_png(image_field, width: int, height: int, name: str = "control_image") -> None:
    if _decode_png(image_field, name) != (width, height):
        raise ValueError(f"{name} dimensions must equal the requested width and height")


def _validate_references(body: dict, req: dict, dimensions: dict) -> dict:
    """FLUX.2 runs the output and all references through the transformer together."""
    references = body["reference_images"]
    if not isinstance(references, list) or not 1 <= len(references) <= MAX_REFERENCE_IMAGES:
        raise ValueError(f"reference_images must be a list of 1 to {MAX_REFERENCE_IMAGES} PNG objects")
    encoded_bytes = 0
    tokens = dimensions["width"] * dimensions["height"] // 256
    for index, field in enumerate(references):
        name = f"reference_images[{index}]"
        width, height = _decode_png(field, name)
        if not (MIN_REFERENCE_SIDE <= min(width, height) and max(width, height) <= MAX_REFERENCE_SIDE):
            raise ValueError(f"{name} sides must be between {MIN_REFERENCE_SIDE} and {MAX_REFERENCE_SIDE} pixels")
        if max(width, height) > MAX_REFERENCE_ASPECT * min(width, height):
            raise ValueError(f"{name} aspect ratio must be at most {MAX_REFERENCE_ASPECT}:1")
        # Charge even a partial 16x16 patch, up to the pipeline's 1 MP resize.
        tokens += min(MAX_REFERENCE_TOKENS, ((width + 15) // 16) * ((height + 15) // 16))
        encoded_bytes += len(field["b64_json"])
    if encoded_bytes > 4 * ((MAX_REFERENCE_TOTAL_BYTES + 2) // 3):
        raise ValueError(f"reference_images exceed the {MAX_REFERENCE_TOTAL_BYTES // (1024 * 1024)} MiB total decoded limit")
    needs = {_REFERENCE_NEED: len(references), _TOKEN_NEED: tokens}
    for key, minimum in needs.items():
        asked = req.get(key, 0)
        if type(asked) is not int or asked < 0:
            raise ValueError(f"yakgrid_requires.{key} must be a nonnegative integer")
        needs[key] = max(asked, minimum)
    return needs


def _validate_guided_requirements(req: dict) -> None:
    missing = [key for key in _GUIDED_REQUIREMENTS if key not in req]
    if missing:
        raise ValueError(f"guided yakgrid_requires is missing exact identity: {', '.join(missing)}")
    for key in ("model", "controlnet_model", "quantization"):
        if not isinstance(req[key], str) or not req[key]:
            raise ValueError(f"guided yakgrid_requires.{key} must be a nonempty string")
    for key in ("revision", "controlnet_revision"):
        if not isinstance(req[key], str) or _REVISION.fullmatch(req[key]) is None:
            raise ValueError(f"guided yakgrid_requires.{key} must be a full lowercase revision")
    if (not isinstance(req["controlnet_config_sha256"], str)
            or _SHA256.fullmatch(req["controlnet_config_sha256"]) is None):
        raise ValueError("guided yakgrid_requires.controlnet_config_sha256 must be lowercase SHA-256")


def _validate_upscale_request(body: dict, req: dict, wait) -> dict:
    req = dict(req)
    if req.get("task", "upscale") != "upscale":
        raise ValueError("yakgrid_requires must describe task=upscale")
    if "upscale" in req and req["upscale"] is not True:
        raise ValueError("yakgrid_requires.upscale is derived from an init_image and a scale; do not state it otherwise")
    forbidden = [key for key in ("prompt", "control_image", "mask_image", "reference_images") if key in body]
    if forbidden:
        raise ValueError(f"an upscale request takes no {' or '.join(forbidden)}")
    if "depth_guide" in req:
        raise ValueError("an upscale request cannot be depth-guided")
    factor = body.get("scale", 4)
    if type(factor) is not int or factor not in UPSCALE_FACTORS:
        raise ValueError("scale must be an integer 2, 3 or 4")
    size = _decode_png(body["init_image"], "init_image", MAX_UPSCALE_IMAGE_BYTES)
    if not (16 <= size[0] <= MAX_UPSCALE_SIDE and 16 <= size[1] <= MAX_UPSCALE_SIDE):
        raise ValueError(f"init_image sides must be between 16 and {MAX_UPSCALE_SIDE} pixels")
    width, height = size[0] * factor, size[1] * factor
    if max(width, height) > MAX_UPSCALE_OUTPUT_SIDE or width * height > MAX_UPSCALE_OUTPUT_PIXELS:
        raise ValueError(
            f"scale={factor} would produce {width}x{height}: beyond the {MAX_UPSCALE_OUTPUT_SIDE} px "
            f"and {MAX_UPSCALE_OUTPUT_PIXELS // 1_000_000} MP output limit")
    for key, value in (("width", width), ("height", height)):
        if key in body and body[key] != value:
            raise ValueError(f"{key} is derived from init_image and scale; send either the image or the size, not both")
    out = dict(body)
    out.update(width=width, height=height, scale=factor, seed=0, init_size=list(size))
    out["yakgrid_wait_s"] = wait
    #: Derived like `inpaint`: an init image and a scale make the task, and the specialist attribute
    #: keeps ordinary `class=imagegen` generation demand off a unit that cannot do it.
    out["yakgrid_requires"] = {"class": "imagegen", **req, "task": "upscale", "upscale": True}
    return out


def validate_request(body: dict) -> dict:
    # How long the caller can wait for YakGrid to find room (seconds): a busy or just-restarted fleet is not a refusal.
    wait = body.get("yakgrid_wait_s", 0)
    if type(wait) not in (int, float) or not 0 <= wait <= 3600:
        raise ValueError("yakgrid_wait_s must be a number of seconds between 0 and 3600")
    req = body.get("yakgrid_requires", {})
    if not isinstance(req, dict) or req.get("class", "imagegen") != "imagegen":
        raise ValueError("yakgrid_requires must describe class=imagegen")
    # The task is derived from what is sent, never declared: an init image and a mask are inpainting
    # (white in the mask is repainted, black kept; outpainting is a blank canvas under a white mask),
    # an init image with a scale is upscaling, and everything else is text to image.
    has_init, has_mask = "init_image" in body, "mask_image" in body
    if has_init and has_mask:
        task = "inpaint"
    elif has_init and ("scale" in body or req.get("task") == "upscale" or "prompt" not in body):
        # An init image with no mask, no prompt and no size is an upscale; a prompt beside a lone
        # init image is an inpaint that lost its mask, and stays a pairing error below.
        task = "upscale"
    elif has_init or has_mask:
        raise ValueError("init_image and mask_image must be paired (an init_image alone needs a scale to upscale)")
    else:
        task = "text_to_image"
    if task == "upscale":
        return _validate_upscale_request(body, req, wait)

    prompt = body.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 12000:
        raise ValueError("prompt must be a nonempty string of at most 12000 characters")
    dimensions = {}
    for key, default in (("width", 1024), ("height", 1024)):
        value = body.get(key, default)
        if type(value) is not int or not 256 <= value <= 2048 or value % 16:
            raise ValueError(f"{key} must be a multiple of 16 between 256 and 2048")
        dimensions[key] = value
    seed = body.get("seed", 42)
    if type(seed) is not int or not 0 <= seed < 2**63:
        raise ValueError("seed must be an integer between 0 and 2**63-1")
    if req.get("task", task) != task:
        raise ValueError(f"yakgrid_requires must describe task={task}" + (" (send init_image and mask_image to inpaint)" if req.get("task") == "inpaint" else ""))
    if "inpaint" in req and req["inpaint"] is not (task == "inpaint"):
        raise ValueError("yakgrid_requires.inpaint is derived from init_image and mask_image; do not state it otherwise")
    if task == "inpaint" and ("control_image" in body or "depth_guide" in req):
        raise ValueError("an inpaint request cannot also be depth-guided")
    if task == "inpaint" and "reference_images" in body:
        raise ValueError("an inpaint request takes no reference_images")
    if "depth_guide" in req and req["depth_guide"] is not True:
        raise ValueError("yakgrid_requires.depth_guide must be literal JSON true")

    guided_keys = ("control_image" in body, "controlnet_conditioning_scale" in body,
                   "depth_guide" in req)
    if any(guided_keys) and not all(guided_keys):
        raise ValueError("control_image, controlnet_conditioning_scale, and depth_guide must be paired")
    if all(guided_keys):
        scale = body["controlnet_conditioning_scale"]
        valid_scale = not isinstance(scale, bool) and isinstance(scale, (int, float))
        if valid_scale:
            try:
                valid_scale = math.isfinite(scale) and 0.8 <= scale <= 1.0
            except OverflowError:
                valid_scale = False
        if not valid_scale:
            raise ValueError("controlnet_conditioning_scale must be a finite number from 0.8 through 1.0")
        _validate_guided_requirements(req)
        _validate_png(body["control_image"], dimensions["width"], dimensions["height"])

    references_need = _validate_references(body, req, dimensions) if "reference_images" in body else {}

    out = dict(body)
    out.update(dimensions)
    out["seed"] = seed
    if all(guided_keys):
        # JSON has one number type: a JavaScript client's `1.0` arrives as `1`, an int, and diffusers' SDXL
        # ControlNet pipeline rejects a non-float scale with a TypeError mid-request (node-a
        # 2026-11-01 12:43:19, HTTP 500 through the ingress). Normalise once here, for every runtime.
        out["controlnet_conditioning_scale"] = float(body["controlnet_conditioning_scale"])
    out["yakgrid_wait_s"] = wait
    if task == "inpaint":
        for name in ("init_image", "mask_image"):
            _validate_png(body[name], dimensions["width"], dimensions["height"], name)
    # The size is part of the need: a unit advertises the largest side it is qualified for (`max_dimension`), and a
    # request is placed only where it fits (a 1024 px request placed on a 768 px unit was refused there, 2026-11-02).
    side = req.get("max_dimension>=", 0)
    if type(side) is not int or side < 0:
        raise ValueError("yakgrid_requires.max_dimension>= must be a nonnegative integer")
    out["yakgrid_requires"] = {"class": "imagegen", **req, "task": task, **({"inpaint": True} if task == "inpaint" else {}),
                               **references_need, "max_dimension>=": max(side, *dimensions.values())}
    return out


def satisfies(attributes: dict, requirements: dict) -> bool:
    return _unit_satisfies(Unit(kind="candidate", footprint={}, attributes=attributes), requirements)


def resolve_worker(view: dict, grant: dict, requirements: dict) -> dict:
    """Resolve the planner's grant, verifying its advertised requirements again."""
    if not grant.get("granted") or not grant.get("device_id") or not grant.get("kind"):
        # The planner says WHY it deferred (`defer_reason`); a bare "could not place it" leaves the caller guessing between
        # a registration gap, a full device and a refusal to respect.
        why = grant.get("defer_reason")
        raise RuntimeError((grant.get("reason") or "YakGrid did not grant a concrete image unit") + (f": {why}" if why else ""))
    matches = []
    for host, data in view.get("hosts", {}).items():
        for node in data.get("nodes", []):
            # A node that starts its worker on the cards the plan names serves a
            # grant whose primary is any of its candidates.
            cards = node.get("device_candidates") or [node.get("device_id")]
            if grant["device_id"] not in cards or node.get("state") != "fresh":
                continue
            for unit in node.get("units", []):
                if unit["kind"] == grant["kind"] and satisfies(unit.get("attributes", {}), requirements):
                    matches.append({"host": host, "peer": node["peer"], "unit": unit,
                                    "cards": list(cards)})
    if len(matches) != 1:
        raise RuntimeError(f"grant resolved to {len(matches)} fresh workers; refusing ambiguous routing")
    return matches[0]
