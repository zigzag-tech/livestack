## ADDED Requirements

### Requirement: Explicit cold language capacity can renew before expiry

An observe-only broker SHALL schedule a verified empty language descriptor for early renewal under the same demand, current registration, measured freshness and bounded concurrency rules as a healthy loaded peer. This SHALL NOT certify service readiness, change residence or extend an observation past expiry. A missing descriptor, failed readiness probe, ambiguous state or device hold SHALL NOT qualify as a verified empty observation.

#### Scenario: A language worker starts cold
- **WHEN** a measured worker explicitly reports no resident units and enters the renewal window while peers are stalled
- **THEN** a new descriptor can complete before the previous observation expires
- **AND** the router can see only actual evidence of cold or warm service under the existing policy

#### Scenario: A renewal crosses a hold, failure or expiry
- **WHEN** a renewal reports a device hold, fails or remains outstanding after the previous observation expires
- **THEN** the old cold descriptor cannot qualify the worker for routing
- **AND** subsequent readers cannot generate duplicate reads while one remains outstanding

#### Scenario: No cold observation is established
- **WHEN** the peer lacks a current measurement or has ambiguous, denied or failed evidence
- **THEN** it receives no additional early cold renewal
- **AND** its existing observation and normal expiry rules remain effective
