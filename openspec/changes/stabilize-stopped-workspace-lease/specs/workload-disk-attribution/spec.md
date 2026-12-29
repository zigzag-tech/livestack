## ADDED Requirements

### Requirement: Worker heartbeats do not mutate a stopped workspace

A worker SHALL protect active execution with its local lease deadline until supervised stop is confirmed. After confirmed stop it SHALL fence the local deadline against further replacement before disk review, while maintaining the remote lease and failure detection through result handoff.

#### Scenario: Upload spans additional renewals

- **WHEN** a stopped attempt is being measured and uploaded during successful authority renewals
- **THEN** the local deadline is zero and its containing directory does not change from those renewals
- **AND** the authority can still receive renewals and acknowledge the result

#### Scenario: Stop is unresolved

- **WHEN** shutdown cannot establish that execution has stopped
- **THEN** post-stop review is not entered and the existing execution lease and loss handling are preserved
