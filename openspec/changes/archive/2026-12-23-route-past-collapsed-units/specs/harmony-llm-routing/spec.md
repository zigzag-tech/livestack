## ADDED Requirements

### Requirement: A collapsed unit does not keep long answers

A resident unit whose measured decode rate is below the collapse floor SHALL NOT count as ready for an answer that would take longer than the short-answer limit there, even with a free slot. The request SHALL be ranked over the fleet by expected finish time, and SHALL stay when no eligible target finishes sooner. A unit without a measured rate SHALL NOT be treated as collapsed.

#### Scenario: Near, free and collapsed

- **WHEN** a request without a speed preference allows 2,500 tokens, the entry node's unit measured 1.6 tok/s and has a free slot, and another warm eligible node measured 67 tok/s
- **THEN** the request is forwarded to the other node with trigger `slow`

#### Scenario: Slower but healthy

- **WHEN** the entry node's unit measures above the floor, was never measured, or the answer is short
- **THEN** placement is unchanged

### Requirement: Background work waits briefly for a fast unit

When the best target is a collapsed unit and an eligible unit measured above the floor is only momentarily unavailable, a request with background urgency SHALL wait for it for a bounded time of at most half of its wait allowance, and SHALL then be served by the best target there is. The time waited SHALL be deducted from the allowance. Requests of any other urgency SHALL NOT wait.

#### Scenario: The fast unit comes back

- **WHEN** the fast node regains room during the wait
- **THEN** the request goes there with its remaining allowance

#### Scenario: It does not come back

- **WHEN** the bound passes
- **THEN** the collapsed unit serves the request

### Requirement: A collapsed unit is a named fault

A node SHALL name each resident unit whose measured decode rate is below the floor in its health answer, and SHALL log the fault at a bounded rate.

#### Scenario: Up but collapsed

- **WHEN** a resident unit measures 1.6 tok/s
- **THEN** `/health` lists it under `slow_units` with that rate
