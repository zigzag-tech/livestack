## ADDED Requirements

### Requirement: Overdue inference is still occupied capacity
A live slot whose predicted end has passed SHALL contribute a positive bounded residual while occupied. The serving queue and a router simulating outstanding sends newer than a sample with spare capacity SHALL account for that residual. Earlier waiters and reserved capacity SHALL retain their urgency and actual deadlines. The estimate SHALL NOT release, retry or move a running request.

#### Scenario: A faster unit is overdue
- **WHEN** all its active slots have missed their predicted finish times
- **THEN** a fresh interactive request cannot see those slots as instantly free
- **AND** the route ledger includes the resulting estimated finish when comparing eligible units

#### Scenario: A slot releases
- **WHEN** the running request leaves and no earlier ticket or reservation stands in the way
- **THEN** the released slot is immediately available without an artificial delay

#### Scenario: A forecast is wrong
- **WHEN** actual waiting reaches the caller's queue limit
- **THEN** the existing admission refusal still applies and no alternative request is submitted
