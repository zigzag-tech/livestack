# Design

## Context

`admission_charge` already returns `(stored_admit, admit, claim)` where `claim` is the exact memory figure `placement.py` debits and uses in `resource_refusal` (`claim` can be below `need` once `_memory_claim` has learned peaks or `admit` floor applies). However `INSERT INTO attempts` never persisted `claim`; placement's next-round `pending` loop recomputed `_memory_claim` per cycle, and `worker.py` wrote `need['memory_bytes']` into `HostLedger` where `hostbroker._host_pools` subtracts `attempt_outstanding_bytes` from `MemAvailable` on top of real usage. Same machine, two different numbers for the same promise.

## Goals / Non-Goals

**Goals:** one stored admission-time claim per attempt shared by placement's running-attempt reservation and the shared host ledger; backward-compatible rolling upgrade in any order; additive schema migration only.

**Non-Goals:** altering learned peak math or pressure gates; retro-filling `memory_claim` onto historical attempts.

## Decisions

1. Add `("attempts", "memory_claim", "INTEGER")` to `store.py`'s existing idempotent `ALTER TABLE ... ADD COLUMN` loop. Nullable so legacy rows and unmeasured hosts (where `admission_charge` returns `claim=None`) stay distinguishable from a real claim.
2. Insert `claim` at attempt creation in `placement.py` and return `memory_claim` in `store._assignment`. Persisting once avoids recomputing `_memory_claim` with a changing `learned` cache mid-attempt.
3. In `placement.py`'s `pending` sum use `a["memory_claim"]` when non-null else `_memory_claim(...)` fallback for legacy rows (same rolling window as pre-upgrade attempts, which finish within minutes).
4. In `worker.py` add pure helper `_ledger_memory_claim(assignment, need)` returning `int(assignment['memory_claim'])` when non-null else `int(need['memory_bytes'])`, and store its result in `self._ledger_attempt`. Using `assignment.get('memory_claim')` means an old scheduler's assignment (key absent) works unchanged on a new worker. TTL remains 90 s so stale entries lapse quickly.

Alternative considered: recompute `_memory_claim` on worker via placement DB access — rejected because workers do not share scheduler DB and recomputation reintroduces drift from placement's charge.

## Risks / Trade-offs

- [Risk] Claim below cap is exceeded by a rare workload spike above learned peak × margin → unchanged risk profile: task placement itself already admits and reserves using this exact `claim` (with `admit` floor when stated), and cgroup `MemoryMax = need` still hard-bounds each attempt's RAM.
- [Risk] Mixed old/new fleet during rollout → both directions degrade to prior cap/recompute behavior only until old attempts end, with no errors on missing key/column (migration runs on store open before queries).

## Migration Plan

Land via branch PR / livestack's release flow. Existing `host_ledger` `attempt` entries carry a 90 s TTL (`LEDGER_TTL_S`); after workers run the updated code they refresh with claim values on the next report (~2–10 s).
