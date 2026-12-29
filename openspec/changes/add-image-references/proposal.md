# Reference images beside a depth guide, and FLUX.2-dev on one 32 GB card

## Why

Callers can guide FLUX.2-dev with a depth map but cannot also say "this object, this material": the image
contract has no field for reference images, and an unknown field is ignored, not refused. The pinned
VideoX-Fun pipeline already takes both in one call (`Flux2ControlPipeline.__call__(image=, control_image=)`).
Separately, the only host that serves the unit needs two cards, because `offload.strategy: granted` keeps
everything on the granted cards and the INT8 model holds about 34 GiB.

**Design record realised:** `_plans/image-depth-guidance.md`. **Stale there:** a depth unit is always
exclusive or `placement: gpu`; a guided request carries exactly one picture.

## What Changes

- `reference_images`: 1 to 4 PNG objects, each checked like `control_image`, with bounds on count, sides,
  aspect ratio, bytes each and bytes in all. Allowed with or without a depth guide; refused for inpainting
  and upscaling.
- The request's need gains `max_reference_images>=: N`, derived from the pictures sent. A unit states
  `max_reference_images` in its worker config, because each reference costs memory in every step.
- The worker refuses by name what it cannot use; the result names every reference used, in order, and the
  gateway refuses a result that does not.
- `offload.host_ram_gib` and `offload.card_gib` beside `strategy: granted`: on one card too small for the model, the blocks that do
  not fit wait in host RAM and stream through the card. Such a unit says `placement: offloaded`.

## Non-goals

- References for inpainting, or for any model but FLUX.2-dev. Streaming over several cards.
- Turning references on for a deployed unit: that is a config change per unit, after a measured run.

## Capabilities

### New Capabilities

- `image-reference-guidance`: reference images in the image contract, their routing and evidence, and the
  single-card streaming placement.

## Impact

`node-py/livestack_node/imagegen/{contract,gateway,worker,runtime,flux2}.py`, their tests, the image README.
Requests without `reference_images` and units without the new config keys behave as before.
