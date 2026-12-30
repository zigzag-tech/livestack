## ADDED Requirements

### Requirement: Post-success release pruning is durable-state-first and non-fatal

After health verification passes, self-update SHALL persist `pending: null` and success state BEFORE best-effort pruning. Pruning SHALL use a Python 3.9 `onerror` chmod-and-retry handler for read-only trees, catch `OSError` per candidate, log bounded warnings naming path and error on failure, and never fail the `updated` outcome. `pruned` SHALL list only removed dirs. Uncaught CLI exceptions SHALL write tracebacks capped at 200 chars per line to stderr before compact stdout JSON.

#### Scenario: Read-only 0555 release dir does not wedge a switched worker
- **WHEN** `_finish_pending` or normal post-switch cleanup prunes a `chmod -R a-w` (`0555` dirs, `0444` files) stale release dir
- **THEN** `pending: null` is already on disk when prune starts, prune chmods and removes the dir (or logs a warning and continues if `rmtree` always fails), and `once()` returns `updated` with `pending` still `None` on disk so the next tick reports `up_to_date` instead of re-entering `_finish_pending`
