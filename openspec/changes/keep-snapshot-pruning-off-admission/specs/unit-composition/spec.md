## ADDED Requirements

### Requirement: Broker retention stays off the admission path

A broker recording an action SHALL finish writing its content-addressed plan snapshot before referencing it. The caller SHALL NOT enumerate the snapshot directory, wait for the retention sweep or queue copies of the plan for cleanup. Retention SHALL coalesce work, bound growth, preserve allocated-byte, file and optional age limits, and report failures separately from writing the current snapshot.

#### Scenario: Slow directory scan

- **WHEN** the broker's retention scan is blocked and two different admissions record actions
- **THEN** both plans complete and their referenced snapshots are readable while the scan is still blocked
- **AND** the store runs at most one sweep at a time

#### Scenario: A recent touch wins

- **WHEN** a snapshot identified as old is refreshed while a scan is running
- **THEN** the stale removal is skipped and maintenance enforces the limits against current observations

#### Scenario: Retention fault

- **WHEN** a sweep or its worker fails after a successful write
- **THEN** the broker records a named maintenance error, the decision retains its snapshot hash and a subsequent sweep can run

#### Scenario: Bound during a stalled sweep

- **WHEN** pending new files or allocated bytes exhaust the storage allowance before the sweep finishes
- **THEN** further growth stops with an explicit storage error, deduplicated evidence remains usable and progress resumes after cleanup
