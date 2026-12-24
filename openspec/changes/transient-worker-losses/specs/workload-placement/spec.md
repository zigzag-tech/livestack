## ADDED Requirements

### Requirement: Losing a transient worker does not spend a job's attempts

When a worker labelled `transient: "true"` is lost while it holds a job, the authority SHALL requeue the job without counting that attempt against `limits.attempts`, for at most `limits.transient_losses` losses per job. The job's reason SHALL name the worker and the loss count. Infrastructure outcomes a worker reports, and losses of any other worker, SHALL count as before. The job's deadline and the maximum queue age SHALL still apply.

#### Scenario: A laptop sleeps repeatedly during a build
- **WHEN** a transient worker's lease expires four times on one job and the worker returns each time
- **THEN** the job is still queued or running, and it succeeds when an attempt completes

#### Scenario: Another worker is available
- **WHEN** a transient worker is lost and another eligible worker is ready
- **THEN** the other worker takes the job, and a late result from the lost attempt does not change it

#### Scenario: The job itself takes the machine down
- **WHEN** a job has used its excused losses and its counted attempts
- **THEN** it fails with cause `worker_lost`
