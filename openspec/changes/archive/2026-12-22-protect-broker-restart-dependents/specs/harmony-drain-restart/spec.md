## ADDED Requirements

### Requirement: A broker restart accounts for linked services

The guarded broker restart SHALL determine which local services would stop with the broker. It SHALL verify that all active linked facades are observable and idle before opening a drain and immediately before activation. It SHALL refuse an unknown service, changed identity or missing activity evidence. It SHALL close its own drain on a refused handover and verify the linked services after a successful restart.

#### Scenario: Work between admissions

- **WHEN** a linked facade reports a request in progress while the broker has no admissions in progress
- **THEN** no broker restart is dispatched and the facade is allowed to finish its work

#### Scenario: A dependent changes mid-drain

- **WHEN** the broker reports drained but a linked process has changed or acquired new work
- **THEN** the command does not restart the broker and cancels its own drain

#### Scenario: Healthy handover

- **WHEN** the dependency set is stable and idle through the drain and the broker restarts
- **THEN** the command succeeds only after both the broker and its affected facades are observable and healthy
