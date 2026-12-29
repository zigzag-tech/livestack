# Proposal

## Why

On 2026-12-28 at 04:24 CST, Harmony's host broker refused `polyasr_first_speaker` ASR model loads on `zz-joe` with `insufficient host memory: need ram_bytes 1.85 GB > free ram_bytes 0.0` while real RAM was mostly idle. `worker.py` wrote each attempt's raw cgroup cap (`need.memory_bytes`, 10–16 GiB) as its host-ledger `attempt` `claim_bytes`, whereas task placement charges `_memory_claim` (learned peak / admission claim). Summing `claim - current` across 3 attempts using ~2 GiB charged **33.9 GiB outstanding**; with more concurrent attempts the summed caps exceeded `MemAvailable - reserve` and `free` hit `0.0` despite tens of GiB of `MemAvailable` and near-zero memory PSI.

## What Changes

- Persist the scheduler's admission-time memory `claim` on each attempt row (`attempts.memory_claim`, additive nullable `INTEGER` column via existing store migration tuple list).
- Include `memory_claim` in assignment payloads and write that value (falling back to `need` cap when null, for legacy rows or unmeasured hosts) as the worker's host-ledger `attempt` `claim_bytes`.
- Charge running attempts' `pending` host memory in placement from their stored admission-time `memory_claim` (same `_memory_claim` fallback for legacy `NULL` rows) instead of recomputing from shifting learned peaks each placement round.

## Capabilities

### New Capabilities

- None.

### Modified Capabilities

- `workload-placement`: running attempts reserve their admission-time memory claim consistently in placement's host-free accounting and the shared host-RAM ledger, exposed on assignment.

## Non-goals

- Changing `_memory_claim` learned-peak formula, cgroup `need` caps, host PSI/swap pressure gates, or model-server claim terms.
- Changing model-load drain policy; jobs whose admitted claims genuinely exceed free RAM still block model loads by design.

## Impact

- Code: `node-py/livestack_node/workloads/store.py`, `placement.py`, `worker.py`; tests in `node-py/tests/test_workload_memory_claim.py`.
- Rolling upgrade: additive nullable column and `assignment.get('memory_claim')` fallback keep old workers and new schedulers compatible in either deploy order. Residual caps drain within 90 s ledger TTL after workers restart/upgrade.
- Docs drawn from (not superseded): `livestack` `host-memory-ledger` design docstrings and `openspec/changes/measured-claim-without-admit/` (which introduced learned claims for placement but left ledger entries on `need`).
