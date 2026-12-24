## ADDED Requirements

### Requirement: Losing a worker does not spend a job's attempts

When any worker is lost while it holds a job, the authority SHALL requeue the job without counting that attempt against `limits.attempts`, for at most `limits.worker_losses` losses per job. The rule SHALL NOT depend on a worker's labels. The job's reason SHALL name the worker and the loss count. Infrastructure outcomes a worker reports SHALL count as before. The job's deadline and the maximum queue age SHALL still apply.

#### Scenario: A worker goes dark repeatedly during a build
- **WHEN** a worker's lease expires four times on one job and the worker returns each time
- **THEN** the job is still queued or running, and it succeeds when an attempt completes

#### Scenario: Another worker is available
- **WHEN** a worker is lost and another eligible worker is ready
- **THEN** the other worker takes the job, and a late result from the lost attempt does not change it

#### Scenario: The job itself takes the machine down
- **WHEN** a job has used its excused losses and its counted attempts
- **THEN** it fails with cause `worker_lost`
