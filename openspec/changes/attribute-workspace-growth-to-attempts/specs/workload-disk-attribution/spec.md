## ADDED Requirements

### Requirement: A shared volume increase does not prove a small job exhausted its workspace

For an otherwise successful Linux native attempt whose final receipt explicitly measures shared filesystem growth at or above its declared disk allowance, a worker SHALL use the same bounded, post-stop review during normal completion and restart recovery. Only a complete measurement of the private attempt workspace strictly below that allowance can disprove the disk breach. The worker SHALL preserve the volume observation separately and SHALL NOT report it as measured job growth after such a finding. The worker SHALL preserve memory, process, cleanup and output checks.

#### Scenario: An unrelated writer fills part of the same volume

- **WHEN** the filesystem increase meets the limit and the stopped native attempt retains a smaller complete workspace
- **THEN** the increase alone does not fail an otherwise successful job
- **AND** its receipt distinguishes volume growth from retained workspace size

#### Scenario: A genuine or unresolved overage

- **WHEN** the workspace reaches its allowance, has an unsupported layout, or cannot be fully inspected within bounded work
- **THEN** the original limit decision remains in force
- **AND** incomplete evidence cannot produce a successful zero reading
