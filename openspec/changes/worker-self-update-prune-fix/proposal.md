## Why

Live positive control on macOS (`xc-mac-studio-apple-2`, `/usr/bin/python3` 3.9) switched and ran `livestack-c8443833` healthily, but `self_update` looped `PermissionError` on `'__init__.py'`. Root cause: `pending: None` was set in memory, but `state.save(state)` ran AFTER `_prune_releases`; `_prune_releases` called `shutil.rmtree` without a read-only retry handler on `chmod -R a-w` (0555/0444) release dirs, so `rmtree` raised `PermissionError` before `state.save` ever persisted `pending: None`. Every next tick re-ran `_finish_pending` and failed on the same prune.

## What Changes

- Persist `pending: None` and `last_outcome: 'updated'` via `self.state.save(state)` BEFORE `_prune_releases`/`_prune_backups` in both normal success and `_finish_pending` recovery paths.
- `_rmtree_best_effort` + Python 3.9 `onerror` callback (`onerror=`, not 3.12 `onexc`) chmods parent dir (`0755`) and entry (`0755` dir / `0644` file) and retries `unlink`/`rmdir` once; logs bounded `logging.warning` naming path and error when removal still fails and never raises. Per-candidate `try/except OSError` keeps pruning remaining candidates within `MAX_PRUNE_PER_RUN` attempts; `pruned` lists only actually removed dirs. Staging cleanup rmtree calls also use `_rmtree_best_effort`.
- CLI outer/inner exception handlers, `daemon_loop` catch, `prepare_switch` and rollback error handlers write full traceback to stderr with each line capped at 200 chars (3-arg `traceback.format_exception`) before printing compact single-line JSON `reason` (bounded, token never printed).

## Capabilities

### New Capabilities
None

### Modified Capabilities
None in `openspec/specs` (refines `workload-worker-self-update` added in `worker-pull-self-update`).

## Impact

- Design record: `_plans/durable-workloads.md` (durable state precedes best-effort cleanup; no silent failures — warnings logged on failed cleanup).
- Code/tests: `node-py/livestack_node/workloads/self_update.py`, `node-py/tests/test_worker_self_update.py`, `node-py/docs/worker-self-update.md`.
- Recovery of live stuck hosts: next tick after deploying fixed self_update code runs `_finish_pending`, health passes, persists `pending: None` before pruning read-only dirs (chmod-retry removes them or warns), and returns `updated` / subsequent tick `up_to_date` with no manual `state.json` edit.
