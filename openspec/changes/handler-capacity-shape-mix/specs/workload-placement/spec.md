## ADDED Requirements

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
