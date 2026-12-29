## ADDED Requirements

### Requirement: LLM placement distinguishes observer gaps from cold capacity

The ranker SHALL retain an LLM peer whose fleet capability is explicitly pending, failed or unavailable as a filtered candidate and identify that reason. A valid residence snapshot SHALL NOT override that exclusion. The absence of optional load measurements alone SHALL NOT disqualify a verified cold target.

#### Scenario: Concurrent refresh with the last descriptor expired
- **WHEN** a residence snapshot still advertises a matching unit but a concurrent observer reports capability pending
- **THEN** the peer cannot be chosen even if it is the only potential cold target
- **AND** the decision identifies the pending observation

#### Scenario: Failure and recovery
- **WHEN** a fresh peer has failed or unavailable capability evidence
- **THEN** the ranker excludes it and identifies the gap without changing readiness lifetime
- **AND** after a successful report an unloaded and unreserved model can again load under the normal placement rules, even without a load estimate
