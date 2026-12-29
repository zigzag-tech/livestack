## Why

2026-12-26 on `xc-mac-studio` (Apple release workers): during `benchday-e2e-handler-release-admin` bursts (6+ handler activations within 5 s), every activation bumps the handler registry's global generation even when the activating handlers are not in the worker's handler set (`handler_sync` has `releases=0` and identical applicable defaults). Each worker's `register()` re-reported `worker/report` on every generation bump and raised `WorkloadError('handler_registry_changed_during_worker_sync', 503)` after 3 moving passes, backing off and stalling Apple release builds. Separately, the authority sat pinned at its `connection_bound` (`32 + 2*worker_principals` = 120 threads vs systemd `TasksMax=128`), logging ~100+ `workload_idle_connection_evicted_at_bound` per minute and dropping/re-evicting connections, and `_admit` could shut down a socket already claimed for a new request between `readline` and `parse_request`.

## What Changes

- `worker.py`: adopt a new global registry `generation` locally (pointer, state and inventory generation) without re-reporting `worker/report` when the worker's effective `defaults`, installed packages and pruned packages are unchanged. Only genuine handler/package changes return `True` for immediate re-report. After the 3 sync passes, return the last authority-accepted `worker/report` response (logged) instead of raising 503 and failing the worker step.
- `network.py` and `http.py`: record an idle victim in `_evicted` under `_slots` before `shutdown`; `mark_busy` reports when a socket was already claimed for eviction, and `http.Handler` (`parse_request` and `handle_one_request`) closes such a socket from its own handler thread without executing the new request. `_evicted` entries are cleared on release (bounded by open connections). Idle eviction of the longest-idle connection and newcomer admission remain unchanged.
- `config.py` and `service.py`: add optional `max_connections` (extra short-request slot share in `connection_bound`, 4..512) to startup `AuthorityConfig` and `ReloadableConfig`, applied at startup and on SIGHUP reload via `reload_principals`, so operators can raise connection headroom without restarting the authority (paired with systemd `TasksMax`).

## Capabilities

### New Capabilities

### Modified Capabilities
- `workload-handler-releases`: worker registry sync distinguishes generation-only churn (unrelated handlers) from changes to this worker's effective defaults or installed packages, and does not fail an accepted worker report when registry generations keep moving.

## Impact

- Design record: `_plans/durable-workloads.md` (bounded, non-starving worker/authority control loop). Nothing in it describes handler registry sync; the generation-only re-report behavior it relied on implicitly is superseded here.
- Code: `node-py/livestack_node/workloads/{worker.py,network.py,http.py,config.py,service.py}`.
- Tests: `node-py/tests/{test_worker_registry_burst_sync.py,test_workload_network.py,test_workload_config.py,test_workload_principal_reload.py}`.
- Operations: worker change rolls out with the next worker release; authority `network.py`/`http.py` changes roll out on next authority release. `max_connections` takes effect live via SIGHUP on an authority running this release (pair with systemd `TasksMax` >= `32 + max_connections + 2*workers` plus non-worker threads).
