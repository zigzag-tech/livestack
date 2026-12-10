# harmony-learned-demand — delta: new capability

## ADDED Requirements

### Requirement: Residency follows observed demand

Harmony SHALL estimate, per unit, how soon it will be wanted again from its real requests,
and SHALL use that estimate for both how long an idle unit stays loaded and whether it
yields. The policy SHALL NOT name any unit, kind or class.

#### Scenario: A model asked for all day

- **WHEN** a unit's requests usually return within minutes
- **THEN** it stays loaded through such pauses without a per-unit setting

#### Scenario: A probe is not demand

- **WHEN** the only requests to a unit are health probes
- **THEN** its estimated demand stays zero and it is released at the idle floor

### Requirement: Waiting is weighed against the caller's patience

Harmony SHALL weigh a wait relative to how long that unit's callers actually wait. The
cost of evicting a unit SHALL include the time its next caller would then be kept out.

#### Scenario: A person speaking and a painting

- **WHEN** an idle image model holds the room, its callers wait minutes, and a request
  whose callers wait seconds arrives
- **THEN** the image model yields, unless its own next request is expected so soon that
  yielding costs more

### Requirement: Learning is bounded, explained and reversible

With too little history Harmony SHALL behave as it does without this capability. No
request SHALL be held off longer than `batch_window_s` by learned demand. Each decision
SHALL record the estimates it used in words, and an operator SHALL be able to turn it off.

#### Scenario: A rare request meets a busy unit

- **WHEN** a rare request waits behind a unit in constant demand
- **THEN** it is served within `batch_window_s`
