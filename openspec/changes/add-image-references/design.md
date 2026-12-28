# Design

**State.** Nothing durable is added. The caller owns the pictures and their SHA-256; the worker config owns
`max_reference_images` and `offload.host_ram_gib`; the node config repeats the attributes, as for every unit.
Identity crosses the gateway/worker boundary as the ordered list of SHA-256 digests.

**What the pipeline does with a reference.** VideoX-Fun `pipeline_flux2_control.py`: each picture above
1024x1024 pixels is scaled to that area, cropped to multiples of 16, VAE-encoded, and its tokens (one per
16x16 pixels, at most 4096) are appended to the image sequence with their own time coordinate. The control
context is padded with zeros over those tokens, so depth steers only the output. The pipeline has no count
limit; 4 is ours. Cost: a 1 MP output is 4096 tokens plus 512 text tokens; every 1 MP reference adds 4096 to
each of the 50 steps.

**Why a need and not a specialist attribute.** The unit is already specialist-only (`depth_guide`,
`inpaint`), so generic demand does not reach it. `max_reference_images` is a number, like `max_dimension`.
A reference request without a depth guide must pin `model` (the `unguided` rule), as any unguided one does.

**Why evidence.** Releases from before this change ignore unknown fields. A new gateway cannot place a
reference request on them (they do not state the attribute), and refuses a result without the digests. An OLD
gateway ignores the field: update the gateway first. A caller that sends `max_reference_images>=` itself is
refused by an old gateway instead of being served without its references.

**Streaming.** Accelerate's CPU dispatch is not used: it sizes torchao weights by logical dtype and its hooks
were never proven on them. `spill_to_host` keeps the non-block weights and as many blocks as fit on the card,
less one slot of the largest block; the others copy in before their forward, and the host tensors are put
back after it, also when it raises. Nothing is copied back. The configured `host_ram_gib` is a refusal bound. `card_gib` caps what the worker takes: a grant's budget is everything free on
the card, so an uncapped streaming worker on an empty card would fill it and leave speech no room.
`strategy: granted` without it still refuses any CPU or disk placement.
