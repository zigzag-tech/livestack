## ADDED Requirements

### Requirement: LLM handover covers the HTTP lifetime

An LLM facade SHALL make all open inference requests visible to the restart guard from entry through response completion or cancellation, including time spent before queue admission. A node drain SHALL defer new cold placement requests with its drain identifier. The guard SHALL refuse to act on unreadable activity evidence. A legacy local LLM without a request counter SHALL require an idle transport check before handover.

#### Scenario: An existing cold request waits on the broker

- **WHEN** the HTTP request is pending before an engine slot exists
- **THEN** the node reports outstanding work and the drain cannot dispatch a restart
- **AND** releasing or cancelling the request returns the counter to zero when it is the last one

#### Scenario: A new cold request during a node drain

- **WHEN** a cold request would ask for a placement after a node drain starts
- **THEN** the node defers it before the broker request and records the matching drain identifier

#### Scenario: Transition from a legacy service

- **WHEN** a legacy local LLM reports idle queues while holding an open client connection
- **THEN** the upgrade guard refuses activation until the listener is observably idle
