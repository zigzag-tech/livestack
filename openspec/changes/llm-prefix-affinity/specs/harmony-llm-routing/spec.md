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
