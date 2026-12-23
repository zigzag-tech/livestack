## ADDED Requirements

### Requirement: Bounded initial discovery for routing
When background refresh is enabled and a fleet source is configured, a requester SHALL report unavailable for routing until a valid fleet view is available. Incoming routing operations SHALL share one initial wait budget measured from startup of at most three seconds and no greater than the fetch timeout. They SHALL NOT perform discovery themselves, prolong that budget, or extend stale validity. A public health response SHALL conceal the source.

#### Scenario: Cold start with concurrent requests
- **WHEN** several requests arrive before the initial view is published and it arrives in budget
- **THEN** the requests proceed through normal selection using the background view and no extra discovery is issued

#### Scenario: Startup deadline and recovery
- **WHEN** no valid view has arrived within the shared budget
- **THEN** requests and readiness report an explicit failure without a fresh wait on every request and a later valid background refresh restores normal operation
