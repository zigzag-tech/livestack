## ADDED Requirements

### Requirement: Preserve the routed classifier boundary

A worker receiving a routed classifier request SHALL pass the route contract and one request ID through each inner chat call. A warm request SHALL be resident-only and SHALL NOT initiate a new placement. The worker SHALL preserve a structured stale conflict before a first success without converting unrelated responses or partially completed batches into retriable route failures.

#### Scenario: A routed classification reaches its worker

- **WHEN** the worker runs two classifier questions through chat
- **THEN** each chat demand carries the original request ID and routing instruction and shares the original wait allowance

#### Scenario: The chosen resident disappeared

- **WHEN** a warm-routed classification finds no matching resident before its first result
- **THEN** the worker returns the structured stale conflict to the original router without loading a model or forwarding the work

### Requirement: Account for measured prompt processing in classifier placement

When pricing a single classifier question the default ranker SHALL retain the one-token output estimate and account for a recent comparable duration on that unit when the capped lower median exceeds twice the measured token-based duration. It SHALL require at least twelve completed comparable local samples within an hour, a most recent sample under fifteen minutes old and a matching revision. It SHALL cap the timing adjustment at five seconds and keep queue and load time separate. A route receipt and its replay SHALL agree about the measurement used. No prompt content is required for this estimate.

#### Scenario: An apparently fast target has a slow prompt history

- **WHEN** measured finish time governs placement for a single question and the eligible worker with the fastest decode is slower after accounting for prompt time
- **THEN** the receipt identifies the service adjustment and count and ordering uses the measured completion times
- **AND** new sends consume their measured service when correcting a still older queue sample

#### Scenario: Inapplicable observations

- **WHEN** the request is ordinary chat, contains several questions or the worker has incomplete, stale, sparse or unrelated evidence
- **THEN** no single-question duration is applied to that estimate or invented for an unmeasured target
