## ADDED Requirements

### Requirement: Separate local admission and occupancy evidence

For an asynchronous local inference queue decision the serving process SHALL include a bounded receipt on its existing demand record. The receipt SHALL name urgency, caller allowance at admission, local capacity and pressure, original and effective wait estimates and the decision. It SHALL distinguish a grant from refusal, deadline expiry and withdrawal. Measured local queue and slot boundaries SHALL use one monotonic clock relative to the request. Unknown boundaries SHALL remain unknown. The evidence SHALL NOT modify admission, routing, metering or client responses.

#### Scenario: Routed request holds a slot

- **WHEN** a request waits during routing and then waits on the local queue before running
- **THEN** the receipt identifies local admission separately from routing
- **AND** occupancy starts at the grant and ends at the first release, independent of response accounting

#### Scenario: Saturation or withdrawal

- **WHEN** a request is turned away, expires or disconnects while waiting before any grant
- **THEN** the receipt identifies the observed disposition and carries no occupied interval

#### Scenario: A grant races a disconnect

- **WHEN** a slot is granted and then discarded on disconnect
- **THEN** a recorded demand row preserves the granted interval without counting a second release

#### Scenario: No local observation

- **WHEN** a request does not reach local admission
- **THEN** no local queue time or occupancy is invented from request elapsed time or the billing header
