## State and ownership

The authority's SQLite database (`handler_registry_generations`, `handler_registry_state`, `workers`) remains the sole durable owner of handler defaults and global generations; ids crossing the boundary are `generation` (integer) and `release_digest` (sha256 hex). The worker owns only its local pointer file (`registry-current.json` in `handler_release_store`), `handler_registry_state`, `handler_inventory` and `handlers` in process.

`connection_bound` open-connection state (`_open`, `_idle`, `_evicted`) lives in the authority process's `BoundedRequests` instance, guarded by `self._slots`. No new durable state is introduced; `max_connections` is validated by `config.py` and applied to `server.max_connections` (an integer read on each `_admit`).

## Decisions

1. Generation-only churn needs no re-report. `_sync_handler_registry` re-downloads/installs packages first, filters `defaults` to this platform, and compares that effective map against `current['defaults']`. Only `changed` (package installed) or `defaults != current['defaults']` can require re-reporting handler configuration. Otherwise it commits the pointer to `sync['generation']` locally, updates `handler_inventory['generation']`, prunes once (returning `True` only if packages were actually pruned and must be re-reported), and returns `False`. Next poll reports the updated pointer naturally.
2. Moving registry is not a registration failure. `worker/report` already returned a valid authority response, so `register()` is registered on the authority even if relevant packages changed 3 times in a row. It logs `handler_registry_sync_still_changing` and returns that response rather than raising 503 and sleeping in the worker fault loop.
3. Eviction claims belong to `_slots`, and execution refusal happens in `parse_request`. `victim.shutdown(SHUT_RDWR)` is kept so a thread blocked in kernel `readline` wakes immediately and frees its slot inside `evict_wait_seconds` (preserving `workload-control-connection` behavior and `test_idle_kept_connections_cannot_starve_a_new_request`). A thread already between `readline` and `parse_request` finds `request in self._evicted` via `mark_busy` returning `True` and returns `False` with `close_connection = True`, so no request body is read and no store mutation runs on an evicted connection.
4. `max_connections` reload is additive-safe. SIGHUP `reload_principals` keeps prior behavior when the key is omitted (`None` leaves current value untouched) and applies it atomically before returning `True`. Invalid values fail schema validation and the whole reload is refused.

## Rollout / blast radius

Worker code reaches Mac workers via livestack worker release rollout. Authority `network.py`/`http.py` requires an authority restart to load new code; do not bounce the shared authority while attempts run — roll out through normal release window or leave runbook. With the new release live, SIGHUP raises `max_connections` without restart. Until then, raising systemd `TasksMax` alone on current code prevents thread-create EAGAIN at `pids.max=128` (current bound is 120).
