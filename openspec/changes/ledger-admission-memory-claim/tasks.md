# Tasks

- [x] 1. Add nullable `attempts.memory_claim` migration column and expose `memory_claim` in `store._assignment`.
- [x] 2. Persist admission `claim` at attempt insert and use stored `a["memory_claim"]` in placement `pending` host-memory sum (with `_memory_claim` fallback for legacy NULL rows).
- [x] 3. Add `_ledger_memory_claim` helper in `worker.py` and use it for `self._ledger_attempt` so host ledger `claim_bytes` records admission claim, with updated comments.
- [x] 4. Run integration/unit tests (`test_workload_memory_claim.py`, `test_host_ledger.py`, `test_host_ledger_drain.py`, `test_workload_store.py`, placement tests) via `uv run --extra dev pytest`, plus `openspec validate` and ship branch.
