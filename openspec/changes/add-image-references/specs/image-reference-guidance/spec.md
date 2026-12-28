# Image reference guidance

## ADDED Requirements

### Requirement: Bounded reference images

A request MAY carry `reference_images`, a list of 1 to 4 objects in the shape of `control_image`: PNG, strict
base64, lowercase SHA-256, at most 8 MiB each and 16 MiB in all, sides from 64 to 4096 pixels, aspect ratio at
most 8:1. They SHALL be accepted with or without a depth guide and refused for inpainting and upscaling. An
invalid one SHALL be refused before admission with its index in the message.

#### Scenario: References and a depth guide in one request

- **WHEN** a valid depth-guided request also carries two valid references
- **THEN** all three pictures are forwarded unchanged and all three shape the result

#### Scenario: One bad reference

- **WHEN** the second reference's SHA-256 does not match its bytes
- **THEN** the request is refused with 400 naming `reference_images[1]`, and no admission is made

#### Scenario: No references

- **WHEN** a request carries no `reference_images`
- **THEN** its requirements, its pipeline call and its result are what they were before this capability

### Requirement: References are asked for by need

The contract SHALL add `max_reference_images>=` with the number sent, or a larger number the caller stated. A
unit SHALL state `max_reference_images` only when its configuration sizes it for that many.

#### Scenario: No unit can use them

- **WHEN** no registered unit states a sufficient `max_reference_images`
- **THEN** the request is refused, and no unit is given it without its references

### Requirement: A reference is used or refused, never dropped

A worker SHALL refuse with 422 a request with more references than it states, saying so. A result SHALL list
the SHA-256 of each reference used, in order, and the gateway SHALL refuse a result whose list differs.

#### Scenario: A worker that ignored the field

- **WHEN** a worker returns a picture without reference evidence for a request that carried references
- **THEN** the gateway answers 503 and does not return the picture

### Requirement: One card smaller than the model

With `offload.strategy: granted`, `card_gib` and `host_ram_gib`, the runtime SHALL plan at most `card_gib` of one
granted card, margin included, SHALL keep the blocks that do not fit in host RAM, within `host_ram_gib`, and SHALL
state `placement: offloaded`. Without `host_ram_gib` it
SHALL still refuse to place anything off the granted cards.

#### Scenario: Same picture

- **WHEN** the same request runs with blocks streamed from host RAM and with all blocks on the device
- **THEN** the pictures are identical on the same device and dtype

#### Scenario: Empty card

- **WHEN** the granted card has more free memory than `card_gib`
- **THEN** the runtime places weights as if only `card_gib` were free

#### Scenario: Grant too small to stream

- **WHEN** the grant cannot hold the non-block weights, the margin and one block
- **THEN** loading is refused and the refusal states the bytes needed
