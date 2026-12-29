## ADDED Requirements

### Requirement: Handler registry sync ignores irrelevant generation churn

When the handler registry generation changes, a worker SHALL re-report to the authority only if its effective platform defaults or retained/installed packages changed, and SHALL NOT fail registration solely because registry generations keep moving.

#### Scenario: Unrelated handler activation burst
- **WHEN** administrators activate handler releases for handlers outside the worker's effective defaults while the worker registers
- **THEN** the worker adopts the observed generation locally in one `worker/report` and `register` completes without `handler_registry_changed_during_worker_sync`

#### Scenario: Relevant release activation still reported before claim
- **WHEN** a default release changes for a handler in the worker's handler set
- **THEN** the worker installs the package, updates its handler configuration and pointer, re-reports its updated inventory to the authority, and only then claims work

#### Scenario: Persistent relevant churn during registration
- **WHEN** relevant handler defaults keep changing beyond three sync passes in one `register` call
- **THEN** the worker returns the last `worker/report` response accepted by the authority instead of raising a 503 registration error
