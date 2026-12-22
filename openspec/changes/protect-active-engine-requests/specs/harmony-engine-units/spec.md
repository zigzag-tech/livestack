## ADDED Requirements

### Requirement: Admitted requests protect their serving unit

While an engine has at least one occupied request slot, the node and host SHALL treat its resident unit as busy for idle eviction. The node SHALL refuse a stale idle-eviction request with HTTP 409 while the unit is serving. A pending ticket alone SHALL NOT assert active service. An explicit consumer lease SHALL remain independent protection.

#### Scenario: One of two requests finishes

- **WHEN** two calls hold slots on the same unit and one releases its slot
- **THEN** the unit remains busy and idle eviction is refused
- **AND** after the final release, ordinary eviction can proceed if no other protection exists

#### Scenario: An older peer reports a queue

- **WHEN** a resident unit reports a positive queue in-flight count but reports no explicit lease
- **THEN** every occupied card is busy in the broker's placement input

#### Scenario: A ticket is waiting

- **WHEN** a unit has pending tickets without an occupied slot or explicit lease
- **THEN** those tickets count as queued demand without marking the unit busy
