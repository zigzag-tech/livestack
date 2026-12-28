# Tasks

- [x] 1. Implement bounded multi-shape shape extraction and shared-ledger round-robin replay in
  `node-py/livestack_node/workloads/capacity.py` (ledger obligation: none — read-only simulation on an
  in-memory ledger; no decision-ledger rows or SQLite writes). Tests:
  `node-py/tests/test_workload_admissible_capacity.py` (all existing tests must pass unchanged, plus
  new tests in task 2).
- [x] 2. Add regression and positive-control tests in `node-py/tests/test_workload_admissible_capacity.py`:
  narrow-selector latest job does not blind capacity on other-selector hosts (the 2026-12-28
  `native_performance` / `os:linux` reproduction); round-robin fairness and bounded `shapes`; positive
  control comparing simulated `admissible_now` with real `store.claim` starts of a mixed batch. Tests:
  `python3 -m pytest node-py/tests/test_workload_admissible_capacity.py
  node-py/tests/test_workload_principal_reload.py -q`.
- [x] 3. Update `node-py/docs/host-health-and-live-capacity.md` to describe shape-mix replay, the new
  `admissible_now` and `shapes` fields, and the bounded `MAX_SHAPES` / `SHAPE_WINDOW_JOBS` limits.
- [ ] 4. Validate OpenSpec (`openspec validate handler-capacity-shape-mix --strict`), merge to `main`,
  roll the tower authority to a release built from merged `origin/main`, and verify live
  `GET /v1/workloads/handlers/benchday.e2e.full.v1/capacity` includes wide-selector `admissible_now`
  on idle hosts and ZZOPS `dispatch-capacity` limit rises so queued branch gates dispatch.
