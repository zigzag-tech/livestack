## Why

Rolling `xc-win-1-native` onto release `2bc78336` exposed two root causes on Windows:
1. `HandlerPackageStore.commit_pointer` ran an unguarded `os.open(self.root, os.O_RDONLY)` to fsync a directory. On Windows `os.open` on a directory fails with `PermissionError` (EACCES) regardless of ACL, so handler registry sync failed on every step and the worker died in `SustainedWorkerFault` after 604s. Separately, `<state_dir>/handler-releases` held a non-inherited DACL granting only SYSTEM/Administrators (no `harmony-worker` ACE): `_private_directory` only rejects untrusted SIDs, so that ACL passed startup validation and then failed writes.
2. `xc-win-1-native` runs BOTH `LivestackWorkloadWorker` and `LivestackCompilationVerifier` from `PYTHONPATH` on the same release. PR #84's Windows self-update switched only the worker's registry `PYTHONPATH`, which would leave the verifier on old launch-contract modules (`launch_contract`, `launch_verifier`, `launch_guard`, `compilation_policy`, `windows_proc`) and cause compilation launch refusals.

## What Changes

- Shared `workloads/fsutil.py` `fsync_dir(path)` helper: no-op when `os.name == 'nt'` (NTFS journals the atomic rename), otherwise `os.open(O_RDONLY | O_DIRECTORY)` + `os.fsync` + `os.close`. Used by `handler_installer.commit_pointer`, `WorkerJournal._sync` (`supervision.py`), `input_cache._save`, `task_environments._atomic_json`, and `engine_activation.atomic` (the last two are Linux/POSIX-only modules today; helper is safe cross-platform). POSIX fsync failures are never swallowed. `environment_quota.py` directory `os.open` calls are `dir_fd`/ioctl handles (not fsync) and stay untouched.
- `HandlerPackageStore.__init__` adds an effective read/write probe (`_writable_directory`: list entries + create/remove probe file) after `_private_directory` and fails startup with named `WorkloadError('handler_registry_directory_not_writable_by_service_account: <path>')` instead of mid-job `SustainedWorkerFault`. `deploy/windows/install-worker.ps1` explicitly creates and `Lock`s `handler-releases` with `'M'` and `/reset /t /c` so non-inherited ACLs and child dirs re-inherit service-account Modify.
- Windows `self_update` co-switches `LivestackCompilationVerifier` (`self_update.verifier_service_name`, default `LivestackCompilationVerifier`; `null`/`""` disables; skipped when `sc.exe query` reports not installed `1060`, non-1060 query errors fail closed): updates both services' `REG_MULTI_SZ` `Environment` `PYTHONPATH` (preserving other entries) with per-service env backups, never touches verifier JSON config, restarts `stop worker -> stop verifier -> start verifier -> start worker` (bounded STOPPED/RUNNING polls), checks BOTH `RUNNING` + target PYTHONPATH in `local_healthy`, and on rollback restores BOTH env backups + worker config backup and restarts/verifies both. Prepare write failure restores worker env, verifier env and worker config together.
- Staging ACL guarantee verified by test and documented: `.stage-*` and final `livestack-*` dirs are direct children of `releases_dir` (default parent of current release `node-py`, e.g. `C:\harmony\releases`), inheriting release-store ACLs, never inside worker `state_dir` or `C:\ProgramData\livestack`.

## Capabilities

### New Capabilities
None

### Modified Capabilities
None in `openspec/specs` (`workload-worker-self-update` is being introduced in change `worker-pull-self-update`; this change adds follow-up requirements to that capability).

## Impact

- Design record: `_plans/durable-workloads.md` (worker durability without interrupting running attempts; launch contract shared between worker and verifier).
- Code: `workloads/fsutil.py` (new), `handler_installer.py`, `input_cache.py`, `supervision.py`, `task_environments.py`, `engine_activation.py`, `self_update.py`, `self_update_platform.py`, `deploy/windows/install-worker.ps1`.
- Docs: `node-py/docs/{worker-self-update.md,windows-worker.md,worker-release-rollout.md}`.
- Tests: `node-py/tests/test_dir_fsync_windows.py` (new), `node-py/tests/test_worker_self_update.py` (multi-service fakes + new co-switch tests), run on Python 3.12 and Python 3.9.
- Operations: `install-worker.ps1` re-run (or documented `icacls ... /reset /t /c`) fixes existing host ACLs; co-switch activates on next worker self-update release roll (worker code only — no authority schema change).
