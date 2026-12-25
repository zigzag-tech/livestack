## ADDED Requirements

### Requirement: Rollout never restarts a host under an exclusive device fence

The rollout executor SHALL NOT select, stage, drain or switch a worker whose host holds an active exclusive device lease, and SHALL wait with `host_fenced:<device>:<owner>`. Unreadable fence state SHALL be `host_fence_unknown[:<reason>]`, never "no fence". The host helper's `switch` SHALL refuse on its own before changing anything. A fence met after selection SHALL abort the roll without counting an attempt or a release failure.

#### Scenario: Training run on the canary's host
- **WHEN** `fenced_exclusive_run --device-id zz-tower0/047c916a --owner histo-reader` holds an exclusive lease on the host of the only listed worker
- **THEN** the executor makes no host change other than a `status` read, drains nothing, and reports `waiting` `host_fenced:zz-tower0/047c916a:histo-reader`

#### Scenario: Fence state unknown
- **WHEN** the host broker unit is installed but refuses the connection, or a worker reported no `device_fences`
- **THEN** the executor waits with `host_fence_unknown:broker_refused_connection`, and the planner skips the worker with `host_fence_unknown`

#### Scenario: Fence begins while the worker drains
- **WHEN** a fence starts after the drain and before the switch
- **THEN** the host helper's `switch` refuses `host_fenced`, the worker is enabled again on its old release, nothing is rejected, and the attempt count is unchanged

#### Scenario: Fence ends
- **WHEN** the lease is released and the broker answers with no active lease
- **THEN** the next tick selects the worker and rolls it as usual

### Requirement: The observe planner reports fenced hosts by name

`rollout.plan` SHALL mark a worker whose roster entry reports an active fence `skipped='host_fenced:<device>:<owner>'`, and one with no or unreadable `device_fences` `skipped='host_fence_unknown'`. A set whose declared canary is skipped this way SHALL wait with that refusal.

#### Scenario: Worker on a fenced host
- **WHEN** a worker reports `device_fences` with an `exclusive` lease
- **THEN** the planner skips it with `host_fenced:<device>:<owner>` and proposes no action for it
