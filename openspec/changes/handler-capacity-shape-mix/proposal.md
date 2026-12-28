# Proposal: handler-capacity-shape-mix

## Why

`GET /v1/workloads/handlers/<h>/capacity` computes `admissible` by replaying placement for the
**single most recent job's spec** (`_template()` in `workloads/capacity.py`). A handler whose jobs
carry different `selector` or `need` shapes therefore has its fleet-wide capacity judged by whichever
job happened to be submitted last:

- Measured 2026-12-28 on benchday's authority: two recent `benchday.e2e.full.v1` jobs carried
  `selector: {"native_performance": "true", "os": "linux"}`. Livestack `admissible` came back as
  **2** (`running` 2 + `admissible_now` 0) on **15** ready e2e seats: all 7 `zz-whitby` seats (16 CPU,
  42 GiB RAM free, CPU `psi_some` avg10 = 0.0%) were refused `capability_absent` for the template's
  narrow selector. Replaying the same ledger for `selector: {"os": "linux"}` (what branch gates
  submit) admitted **3** more jobs on `zz-whitby` immediately.
- ZZOPS's conductor (`effectiveOutstanding`) sizes its handler-wide in-flight circuit from `admissible`.
  `admissible` = 2 closed ZZOPS's circuit and left **43 branch gates queued** (`dispatch_pending`) while
  `zz-whitby` sat idle.
- `capacity.py` also mixed `running` into `admissible_now` loop accounting (`entry["running"]` was
  counted only on seats visited in a pass that never placed simulated jobs there), so running jobs
  were not separated from simulated headroom cleanly.

## What changes

- `capacity.py` derives a **bounded set of demand shapes** (canonical `(selector, need, admit)`)
  from the handler's recent jobs (bounded window `SHAPE_WINDOW_JOBS = 64`, at most `MAX_SHAPES = 8`
  shapes, most frequent first), rather than one latest job.
- It replays placement over that shape mix in **round-robin cycles** (rotated start each cycle so no
  shape permanently wins host ties) against **one shared placement ledger**, placing at most one job
  per shape per cycle. A shape that cannot fit (`capability_absent`, memory, worker busy) never
  prevents another shape from placing.
- Running attempts of the handler on counted seats are counted once per worker, up front, and
  `admissible` remains `running + admissible_now` (never above `ready_workers`). Single-shape behavior
  (including `basis` strings, `charge`, `hosts[].refused`) is unchanged.
- The response adds explicit `admissible_now` (new jobs admissible now, without running jobs) and a
  bounded `shapes` breakdown (`selector`, `need`, `weight`, `admissible_now`) so callers and operators
  can see per-shape headroom; `hosts[].refused` is reported for workers neither running nor simulated
  for the primary (most frequent) shape.

## Design record

Realises `_plans/one-job-fabric.md` (the workload authority as job fabric; placement admission over
shared host resources). What is stale in the surrounding record: `_plans/one-job-fabric.md` bounds
concurrency by principal and seats, and `node-py/docs/host-health-and-live-capacity.md` (the live
runbook for this route) states the charge comes from the handler's latest job. That single-job
assumption is stale for multi-selector handlers; this change replaces it with bounded shape-mix
replay and updates `host-health-and-live-capacity.md` to match. Nothing in the design changes durable
state ownership.

## Impact

- Code: `node-py/livestack_node/workloads/capacity.py` only (uses existing `placement.admission_charge`,
  `resource_refusal`, `debit` — the exact functions `place` uses).
- API: additive JSON fields (`admissible_now`, `shapes`); `admissible`, `ready_workers`, `hosts`,
  `charge`, `basis` keep their types and single-shape values. No ZZOPS change or redeploy required.
- Tests: `node-py/tests/test_workload_admissible_capacity.py` and
  `node-py/tests/test_workload_principal_reload.py`.
