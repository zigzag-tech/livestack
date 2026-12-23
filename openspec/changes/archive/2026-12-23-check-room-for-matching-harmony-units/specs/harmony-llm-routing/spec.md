## ADDED Requirements

### Requirement: Capacity is measured for the requested unit

The router SHALL evaluate a candidate's measured free memory and reclaim against units that can serve the complete request, honoring specialist-only attributes. A resident or cold unit that cannot serve the request SHALL NOT establish warmth, waive a shortfall, or cause a refusal by its own size. Ranking SHALL prefer an eligible unit that fits without eviction over one needing reclaim at the same distance and SHALL retain a node with inconclusive memory evidence for host admission.

#### Scenario: Another model cannot fit

- **WHEN** a cold node has one eligible 9.1 GB unit, an unrelated 22.5 GB unit and 12.7 GB free
- **THEN** the node is eligible for cold routing regardless of unit declaration order

#### Scenario: A smaller resident cannot serve the request

- **WHEN** all eligible units would exceed measured free memory plus permitted reclaim
- **AND** an ineligible unit is already resident
- **THEN** ranking rejects the candidate and records the measured shortfall for an eligible unit

#### Scenario: Room is inconclusive

- **WHEN** one eligible cold unit is too large and another has no measured footprint
- **THEN** the router does not reject the node for a proven memory shortfall and does not count it as known to fit
