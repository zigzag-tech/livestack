## State and ownership

`SelfUpdater.state` (`<state_dir>/self-update-state.json`) remains owned by the lock-holding updater. State transition `pending -> None` is a committed fact about the verified worker process and is saved atomically BEFORE post-success cleanup. Cleanup outcomes are non-durable side effects (logged warnings; `pruned` list in returned JSON only) and never gate or roll back state. Ids crossing boundary unchanged: release names `livestack-<sha8>`, dir paths under `releases_dir` and `<state_dir>/self-update-backups`. No token or config body enters `state.json` or stderr tracebacks (traceback frames reference `self_update` code lines, lines truncated to 200 chars).

## Decisions

1. Order: health pass -> `state.save(pending=None, ...)` -> best-effort prune -> return. Eliminates re-entry loop even if process dies or prune throws unexpectedly.
2. `onerror(func, path, exc_info)` (not `onexc`) for Python 3.9 support on stock macOS `/usr/bin/python3`: chmod parent dir first because POSIX `unlink` permission depends on parent directory write bit, not file mode. Only `os.unlink`/`os.rmdir` retried directly; other callbacks log warning and outer per-candidate `try/except OSError` handles any residual failure.
3. Direct `sys.stderr.write` + flush in `_log_exception` (instead of `logging.error`) guarantees traceback lands on process stderr even when root logging was already configured by an embedding process/pytest, without double-printing under default `basicConfig`.
