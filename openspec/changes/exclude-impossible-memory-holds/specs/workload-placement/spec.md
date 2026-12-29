## ADDED Requirements

### Requirement: Waiting work only holds memory it could obtain

For both aged and higher-priority waiting jobs on a measured host, the authority SHALL test the same memory claim used by admission against the eligible worker's memory ceiling and the host's physical memory minus its fixed reserve. A worker failing either bound SHALL NOT hold the host for that job. The authority SHALL continue considering other eligible workers. Temporary consumption by running work or service spikes SHALL NOT by itself make a hold impossible. Unmeasured capacity checks and runtime limits SHALL remain unchanged.

#### Scenario: A declared minimum fits and the measured claim cannot fit

- **WHEN** the declared minimum fits a worker but the claim exceeds either the worker ceiling or the physical capacity after reserve
- **THEN** that worker does not create a hold against a smaller job
- **AND** the larger job does not receive an admission

#### Scenario: A feasible holder waits for capacity

- **WHEN** the measured claim fits the worker and host after reserve but temporary consumption prevents admission
- **THEN** waiting work preserves its ordinary priority or aging hold
- **AND** the authority leaves the running work in place
