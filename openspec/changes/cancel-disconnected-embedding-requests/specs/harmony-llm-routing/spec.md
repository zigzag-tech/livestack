## ADDED Requirements

### Requirement: Embedding forwarding ends with its caller

After reading the request body the fleet embedding gateway SHALL stop forwarding and waiting on a disconnected caller. A process node admitting that embedding POST SHALL cancel the pending admission and SHALL NOT submit the request to the worker after observing a disconnect. A grant acquired at cancellation SHALL be released exactly once and SHALL NOT count as delivered service. This SHALL NOT change the connected caller's routing, model, authorization, queue bounds or response body.

#### Scenario: A disconnected request awaits admission

- **WHEN** an embedding caller leaves while the process node awaits a broker response
- **THEN** the gateway closes its outgoing request, the process node stops waiting and no worker inference starts for that request
- **AND** the abandoned request cannot be counted as a success

#### Scenario: Departure races a grant

- **WHEN** an admission grant completes while a disconnect or task cancellation is being processed
- **THEN** the request's hold is removed without a duplicate release or a new worker call
- **AND** another active request still owns its own hold

#### Scenario: A gateway waits after a busy response

- **WHEN** the downstream departs before the next embedding transfer
- **THEN** the gateway sends no new request for that caller

#### Scenario: The caller stays connected

- **WHEN** a supported embedding request waits for capacity, gains admission and completes
- **THEN** normal worker selection and the same response bytes and status reach the caller
- **AND** the request holds its grant through service and releases it when finished
