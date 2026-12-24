## ADDED Requirements

### Requirement: Preserve provider outcomes queued before a dictation socket closes

When an upstream dictation write encounters a closed WebSocket, the router SHALL stop writing to that socket and consume remaining upstream frames in order through its normal admission and disclosure rules. An explicit queued refusal SHALL remain visible in the operator record. Closure SHALL NOT grant another placement or relax the limit on resending audio.

#### Scenario: A refusal is waiting before the audio write

- **WHEN** an upstream sends a start acknowledgement, refuses the request and closes before a queued client write
- **THEN** the private refusal reason reaches the route record and the public reply contains no provider details

#### Scenario: A completed result races with an audio write

- **WHEN** a final result is already buffered on the closed provider connection
- **THEN** the client receives the permitted result once, and the session cannot be placed again
