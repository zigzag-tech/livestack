# Spec Delta

## ADDED Requirements

### Requirement: Running attempts share one admission-time memory claim across placement and host ledger

Each admitted attempt on a measured host SHALL record the scheduler's admission-time memory claim once on the attempt row and expose it in its assignment. Placement's host-free accounting and the worker's host-RAM ledger entry SHALL charge that same stored claim rather than raw cgroup caps or independently recomputed peaks; legacy rows without a stored claim MAY fall back to the pre-upgrade claim rule.

#### Scenario: Assignment and worker ledger carry the same claim

- **WHEN** a job with a `10 GiB` cgroup cap is admitted with a `3 GiB` memory claim and runs
- **THEN** its assignment carries `memory_claim = 3 GiB`, and its host ledger entry records `claim_bytes = 3 GiB` so the host broker's outstanding charge is `3 GiB - current`, not `10 GiB - current`

#### Scenario: Legacy assignment without memory_claim keeps cap behavior

- **WHEN** an attempt row or assignment has no `memory_claim` (created before the upgrade or on an unmeasured host)
- **THEN** the worker's ledger entry falls back to `need.memory_bytes` and placement's pending sum falls back to its pre-upgrade claim computation without error
