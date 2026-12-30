## ADDED Requirements

### Requirement: A caller can refuse slow service
The request language SHALL accept `decode_tok_s>=N` and `decode_tok_s>N` and reject every unit measured slower within the last 10 minutes.

#### Scenario: the only unit is too slow
- **WHEN** the only unit that meets the declared clauses was measured below the floor in the last 10 minutes
- **THEN** the request is refused and the reason names the floor and the measured rate

#### Scenario: no recent measurement
- **WHEN** a unit has no decode measurement from the last 10 minutes
- **THEN** the floor does not reject it

#### Scenario: an unmeasured copy of a slow model
- **WHEN** a unit has no recent measurement and another unit of the same model on its node was measured below the floor
- **THEN** both are rejected

#### Scenario: the planner is asked for room
- **WHEN** a node must admit a request and one of its units is below the floor
- **THEN** it asks for a unit that meets the floor by name, or refuses when it has none

### Requirement: Prices use present speed
Finish estimates SHALL use the median decode rate of the last 10 minutes when it has at least 3 samples, else the solo rate.

#### Scenario: a unit slowed by its own load
- **WHEN** a unit's solo rate is 22 tok/s and its recent rate is 3 tok/s
- **THEN** it is priced at 3 tok/s

### Requirement: A prompt queue refusal gets one more try
The router SHALL send a request refused with 429 within 2 seconds once more, only to a loaded target with a free slot.

#### Scenario: a free slot elsewhere
- **WHEN** the chosen target refuses at once and another loaded target shows a free slot
- **THEN** the request is sent there once

#### Scenario: refused after waiting
- **WHEN** the refusal arrives after the request waited in the queue
- **THEN** the refusal is returned to the caller
