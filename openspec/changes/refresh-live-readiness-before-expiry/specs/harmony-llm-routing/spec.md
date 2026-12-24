## ADDED Requirements

### Requirement: Active readiness is renewed before expiry

An observe-only fleet broker with a positive descriptor lifetime SHALL allow an active peer with measured residence, fresh membership and an explicit ready descriptor to renew during the last third of its lifetime, at most five seconds early. The existing concurrency limit and single refresh owner SHALL apply. Scheduling SHALL NOT extend a descriptor lifetime. A missing, failed or negative observation SHALL NOT be advanced for renewal. A dispatching host SHALL retain its existing cadence.

#### Scenario: A second reader arrives during renewal

- **WHEN** an ordinary fleet read starts a renewal of an active peer before expiry and the response has not completed
- **THEN** a concurrent reader can see the original positive observation only for its remaining lifetime
- **AND** no duplicate read or wait is started

#### Scenario: Renewal cannot establish readiness

- **WHEN** the original deadline passes without a new proof or the renewal fails earlier
- **THEN** the observer reports pending or failed readiness respectively
- **AND** only a new positive observation from the current registration can supply readiness again
