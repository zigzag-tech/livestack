## ADDED Requirements

### Requirement: LLM placement respects observed device reservations

The capability of a locally brokered LLM node SHALL report a placement hold when all candidate devices are held in draining, exclusive or expired draining states. The observation SHALL use only a bounded read of the configured local lease endpoint. It SHALL preserve readiness evidence, residency and in-flight counters, disclose no lease identity, and distinguish an unverifiable read from a verified free card. Load and reservation authority SHALL remain with the host broker.

#### Scenario: Only a reserved unloaded device matches
- **WHEN** the host reports an active reservation on the worker's only device
- **THEN** the fleet ranker excludes it even when it would otherwise be eligible to load
- **AND** after a verified release the worker becomes eligible under normal rules

#### Scenario: Reserved resident and unrelated devices
- **WHEN** the worker's device starts draining while its model is resident
- **THEN** the capability reports the hold while preserving load and residency evidence
- **AND** a reservation on a different device alone does not block this worker

#### Scenario: The local lease read fails
- **WHEN** the local lease endpoint is unavailable, slow or produces an unverifiable active set
- **THEN** discovery exposes an explicit unverified hold within its deadline
- **AND** simultaneous probes do not multiply outstanding lease reads or recurse through fleet discovery
