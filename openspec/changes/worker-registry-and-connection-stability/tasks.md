# Tasks

Ledger obligation: none. This change touches workload handler-registry sync and HTTP connection admission; no placement, routing or residency decision of the inference planners is involved.

- [x] 1.1 `worker.py`: local adoption of generation-only `handler_sync` bumps and non-503 return of last accepted report after bounded sync passes. Tests: `tests/test_worker_registry_burst_sync.py` (unrelated activation per report churn, relevant release download/activate/re-report inventory, forced non-convergence).
- [x] 1.2 `network.py` / `http.py`: `_evicted` claim tracking and `parse_request`/`handle_one_request` refusal of evicted connections. Tests: `tests/test_workload_network.py` (newcomer admitted at bound, partial uncommitted request never executes `store.register`, `_evicted` drained, no non-socket handler errors), `tests/test_workload_keepalive.py` (existing longest-idle eviction + transparent reconnect green).
- [x] 1.3 `config.py` / `service.py`: `max_connections` startup and SIGHUP-reloadable setting. Tests: `tests/test_workload_config.py`, `tests/test_workload_principal_reload.py`.
