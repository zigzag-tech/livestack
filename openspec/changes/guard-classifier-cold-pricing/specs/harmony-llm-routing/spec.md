## ADDED Requirements

### Requirement: A conflicting tenant limits single-question cold estimates

For one classifier question with one expected token, when a reported resident on the same device cannot coexist with even the smallest eligible cold unit, the ranker SHALL NOT price a clean load as faster than a warm choice. Among cold choices it SHALL prefer a measured fit without this conflict. It SHALL retain sole candidates for ordinary host admission, preserve hard filters and budgets, and expose its evidence in default replay. Unknown memory, a resident on another card or the requested unit's own stale residency SHALL NOT independently create a conflict.

#### Scenario: A shorter nominal load would require displacement

- **WHEN** a cold target has a measured eight-second start, a competing 21 GiB resident on a 24 GiB card and an eligible 19 GiB unit, and a warm target has a sixteen-second estimate
- **THEN** the warm target wins and the decision explains the competing resident even if the free measurement predates the resident

#### Scenario: A stale resident flag contradicts readiness

- **WHEN** neither candidate is ready and the nearer one reports both the requested unit and an incompatible co-resident
- **THEN** an otherwise eligible cold peer with measured room and no such conflict wins and default replay agrees

#### Scenario: No proven alternative

- **WHEN** only the conflicting cold target remains eligible
- **THEN** the broker may still admit it and the request gains no new attempt

#### Scenario: No cross-traffic penalty

- **WHEN** observations concern another device, a warm target, chat, or multiple questions
- **THEN** existing ordering rules still apply
