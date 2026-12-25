## ADDED Requirements

### Requirement: A prompt prefix held by a server counts by what it saves
When an LLM request carries a prefix handle, the ranking SHALL price each eligible target as expected wait, network, the
uncached part of the prompt and the expected output, and SHALL prefer the cheapest. A held prefix SHALL NOT place a
request behind a wait longer than the time the prefix saves.

#### Scenario: The holder is free
- **WHEN** two targets are otherwise equal and one holds the request's prefix
- **THEN** that one is chosen, and its row names the reuse it was credited

#### Scenario: The holder is busy
- **WHEN** the holder's expected wait exceeds the time the prefix saves
- **THEN** the other target is chosen

### Requirement: Only LLM requests are placed by a prefix
A prefix handle SHALL NOT change the ranking of any kind other than `llm`. An LLM target that does not report prefix
reuse SHALL be priced as holding nothing.

#### Scenario: Speech with a handle
- **WHEN** a speech request carries a prefix handle
- **THEN** its ranking equals the ranking without one

### Requirement: A prefix handle is a hint
A handle whose holder is gone, full or wrong SHALL cost at most the normal retry, never the request.

#### Scenario: The holder restarted
- **WHEN** the named holder is down and another eligible target is up
- **THEN** the request is served by the other target

### Requirement: The stable part of a prompt is read once
When a chat request marks where its stable part ends and the unit's engine can resume only from a checkpoint, the node
SHALL read that part on its own before the first request that needs it, once per engine process, in the caller's slot.
It SHALL do so again after the engine reports the part was not reused. A prime that fails SHALL NOT fail the request.

#### Scenario: Two prompts with the same rules and different questions
- **WHEN** two requests share a marked stable part and differ after it
- **THEN** the second reuses the stable part, and its demand record says how many tokens were reused

#### Scenario: The engine dropped it
- **WHEN** the engine reports it reused less than half of a part the node had read
- **THEN** the next request with that part reads it again

#### Scenario: The prime fails
- **WHEN** the engine refuses or times out on the stable part
- **THEN** the request is served as if it had no mark

### Requirement: A router counts its own sends
When a router ranks LLM targets, it SHALL correct each node's reported queue by the calls it sent there and the answers
it received since that node sampled its load. A call the sample already saw SHALL NOT be counted twice, and a call whose
caller vanished SHALL stop counting after its timeout. Speech and embedding ranking SHALL NOT change.

#### Scenario: A burst between two samples
- **WHEN** four concurrent calls reach a router whose view shows two equal servers with two free slots each
- **THEN** each server gets two

#### Scenario: An answer since the sample
- **WHEN** a sample showed a server full and one of the router's own calls there has ended since
- **THEN** the server is ranked as having a free slot

#### Scenario: A burst onto a full server
- **WHEN** several calls are ranked in one instant and the sample showed a server full
- **THEN** each call sent there makes that server's expected wait longer for the next
