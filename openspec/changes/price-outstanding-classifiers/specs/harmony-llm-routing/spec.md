## ADDED Requirements

### Requirement: Outstanding classifications inform warm finish estimates

For one-question classification the request router SHALL consider only its own unanswered first attempts sent warm to an unambiguous matching endpoint, device, unit and measured revision. With at least two such requests older than five seconds on a saturated warm unit, the ranker SHALL floor a measured finish estimate at the second oldest age capped at sixty seconds. An applied floor SHALL be identifiable in the route receipt and reproducible from saved placement facts. It SHALL NOT change the queue or service measurements, eligibility, admission budget, request contents or attempt policy.

#### Scenario: Sample already counted the requests
- **WHEN** a warm unit has no free slot and two unanswered warm classifications are thirty and twenty seconds old at the router despite a recent queue sample counting both
- **THEN** a ten-second finish estimate rises to twenty seconds, and replay reaches the same comparison against an eligible alternative

#### Scenario: Evidence ceases to apply
- **WHEN** one of the two attempts finishes, moves, expires, receives response headers, or refers to a different revision
- **THEN** the router discards that evidence and a cached view or peer cannot restore it

#### Scenario: No extrapolation to other work
- **WHEN** a unit is cold, has spare capacity, lacks a measured price, or a request is for chat or several questions
- **THEN** outstanding classification ages do not affect its finish comparison
