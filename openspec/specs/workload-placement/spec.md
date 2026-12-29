# workload-placement Specification

## Purpose
TBD - created by archiving change handler-priority-classes. Update Purpose after archive.

## Requirements

### Requirement: Handler priority classes

The authority SHALL accept `limits.handler_priority`, a map of at most 64 handler ids to integers in [0, 1000000]. A queued job's effective priority SHALL be the greater of its own `priority` and its handler's declared class. Non-starved queued jobs SHALL be considered in descending effective priority, then age. Jobs older than `starvation_seconds` SHALL continue to be considered first. An absent map SHALL leave placement unchanged.

#### Scenario: A release handler outranks the e2e queue
- **WHEN** a job of a handler declared at 1000 and a job of an undeclared handler are both queued
- **THEN** the declared handler's job is placed first when both fit

### Requirement: A waiting higher-priority job holds host resources against lower priority

When a queued job is refused only for lack of free resources (CPU, memory, disk) on a host whose capacity could ever satisfy it, placement SHALL, for the rest of that round, charge the job's admission to that host against every job of strictly lower effective priority. A lower job that fits in what remains SHALL still be placed. Jobs of equal priority SHALL NOT be bound. Running attempts SHALL NOT be preempted. A lower job refused solely because of such a charge SHALL carry blocker code `held_for_higher_priority` naming the holding job.

#### Scenario: Room freed by a finishing attempt goes to the waiting release build
- **WHEN** a release job needing 16 GiB waits on a host with 8 GiB free and an e2e job needing 8 GiB is queued
- **THEN** the e2e job is not placed, its blocker is `held_for_higher_priority`, and after 16 GiB frees the release job is placed

#### Scenario: A lower job needing a different dimension is unaffected
- **WHEN** the release job waits only for CPU and a lower job asks only for memory that is free
- **THEN** the lower job is placed

#### Scenario: Aging still applies
- **WHEN** a lower job has waited past `starvation_seconds`
- **THEN** it is considered before higher-priority jobs and holds what it lacks

### Requirement: Operation profiles and delivery intent influence feasible placement
Workloads SHALL declare bounded resource profiles and optional result-delivery intent. Placement SHALL keep resource samples scoped to comparable profiles and account for delivering a usable result among eligible workers. Missing evidence SHALL remain unknown. Preferences SHALL NOT override admission, physical-host policy or execution limits.

#### Scenario: Large output favors a feasible local producer
- **WHEN** a local candidate fits and its usable-result estimate is better after transfer cost
- **THEN** it is preferred with attributable decision evidence

#### Scenario: Local capacity cannot serve the job
- **WHEN** the local host is busy, excluded or lacks required resources
- **THEN** placement considers other eligible candidates without relaxing requirements

#### Scenario: Operations share a handler
- **WHEN** two build operations have different resource profiles
- **THEN** observations from one do not teach the other's admission claim

#### Scenario: A profile without delivery intent ranks by measured build time
- **WHEN** a job declares a resource profile but no delivery intent, and at least one feasible candidate host has succeeded builds recorded for that profile
- **THEN** placement admits the feasible candidate with the lowest median recorded build time, charges an unmeasured host the slowest recorded build for the profile, and records the ranking as decision evidence
- **AND** when no feasible candidate has a recorded build for the profile, the scheduler's choice is unchanged

### Requirement: Handler capacity reflects the handler's bounded job-shape mix

`GET /v1/workloads/handlers/<handler>/capacity` SHALL compute `admissible_now` by replaying placement's
own admission charge, fit test and per-host debit over a bounded set of job shapes derived from the
handler's recent jobs, rather than from only the single most recent job. A shape that cannot place on a
host for selector or capability reasons SHALL NOT prevent other shapes from placing on that host or on
other hosts. Shapes SHALL be evaluated round-robin against one shared simulated ledger with at most one
simulated job per shape per cycle, so no shape permanently monopolizes shared host resources.

The response SHALL keep `admissible` equal to the handler's running attempts on counted seats plus
`admissible_now`, never above `ready_workers`, and SHALL include `admissible_now` (new jobs admissible
now) and a bounded `shapes` list describing each simulated shape's `selector`, `need`, `weight` and
`admissible_now`. The number of simulated shapes and the recent-job window SHALL be bounded by fixed
constants independently of job history and queue length. Running attempts SHALL be counted once per
worker independently of simulated jobs.

#### Scenario: Narrow-selector latest job does not hide wider-selector capacity

- **WHEN** the most recent job for a handler requires a label (such as `native_performance: "true"`)
  that only some seats carry, while earlier recent jobs of the same handler require only `os: linux`,
  and another physical host has idle `os: linux` seats and free host CPU and memory
- **THEN** `admissible_now` is greater than zero and includes placements on the `os: linux` host
- **AND** `hosts` for the `os: linux` host shows `admissible_now > 0` rather than only
  `capability_absent` refusals

#### Scenario: Shapes share a bounded host budget fairly

- **WHEN** two shapes of the same handler compete for the same limited host CPU or memory that fits
  fewer jobs than one full pass of either shape alone would take
- **THEN** shapes alternate simulated placements in round-robin cycles with a rotated start index
- **AND** the sum of simulated `admissible_now` never exceeds what placement's ledger budget allows
  and never exceeds `ready_workers - running` on simulated seats

#### Scenario: Single shape positive control still matches real claims

- **WHEN** all recent jobs of a handler share one `(selector, need, admit)` shape and real jobs of that
  shape are claimed through placement
- **THEN** the number of jobs that actually start equals `admissible_now` (and `admissible` equals
  `admissible_now` before any are running)
- **AND** `hosts[].refused` and single-shape `basis` and `charge` values are unchanged

#### Scenario: Bounded shape count under diverse job history

- **WHEN** a handler has more distinct recent `(selector, need, admit)` combinations than `MAX_SHAPES`
- **THEN** `shapes` contains at most `MAX_SHAPES` entries
- **AND** capacity is still computed without reading unbounded job history

### Requirement: Running attempts share one admission-time memory claim across placement and host ledger

Each admitted attempt on a measured host SHALL record the scheduler's admission-time memory claim once on the attempt row and expose it in its assignment. Placement's host-free accounting and the worker's host-RAM ledger entry SHALL charge that same stored claim rather than raw cgroup caps or independently recomputed peaks; legacy rows without a stored claim MAY fall back to the pre-upgrade claim rule.

#### Scenario: Assignment and worker ledger carry the same claim

- **WHEN** a job with a `10 GiB` cgroup cap is admitted with a `3 GiB` memory claim and runs
- **THEN** its assignment carries `memory_claim = 3 GiB`, and its host ledger entry records `claim_bytes = 3 GiB` so the host broker's outstanding charge is `3 GiB - current`, not `10 GiB - current`

#### Scenario: Legacy assignment without memory_claim keeps cap behavior

- **WHEN** an attempt row or assignment has no `memory_claim` (created before the upgrade or on an unmeasured host)
- **THEN** the worker's ledger entry falls back to `need.memory_bytes` and placement's pending sum falls back to its pre-upgrade claim computation without error
