## ADDED Requirements

### Requirement: Initial observer publication can require measured service classes

An observe-only broker configured with startup service classes SHALL publish its first complete discovery response only after every required class is present in one current view, or the 30-second registration window has expired. Each class SHALL be supported by an explicitly ready fresh peer with a measured unit declaring that class. This condition SHALL NOT trigger additional probes, authorize a target or extend the lifetime of an observation.

#### Scenario: Registration is incomplete

- **WHEN** a required class is missing before the startup deadline
- **THEN** the discovery response is HTTP 503 with a named pending reason and missing classes
- **AND** an overlapping partial read cannot claim a complete view from another reader

#### Scenario: All classes arrive together

- **WHEN** a current view meets all startup classes
- **THEN** it can be published and the gate opens
- **AND** a subsequent loss remains visible under the ordinary rules

#### Scenario: A registration never arrives

- **WHEN** the deadline passes with required classes missing
- **THEN** the observer returns the measured inventory with an explicit degradation naming the missing classes
- **AND** it publishes no substitute service

#### Scenario: No declaration applies

- **WHEN** the broker dispatches work or no startup classes are configured
- **THEN** it keeps the usual first inventory behavior
