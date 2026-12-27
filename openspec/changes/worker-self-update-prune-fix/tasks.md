# Tasks

Ledger obligation: none (cleanup and CLI error reporting only; no planner/rollout decision change).

- [x] 1.1 Durable `pending=None` save before prune in both paths + best-effort chmod-retry `onerror` rmtree + per-candidate isolation and bounded warnings + `_log_exception` on stderr with <=200-char lines. Tests: `tests/test_worker_self_update.py` (real `0555`/`0444` read-only dir removed by prune, `_finish_pending` with `rmtree` always raising `OSError` still returns `updated`, disk `pending` already `None` when prune spy runs, next `once()` returns `up_to_date` without re-running `_poll_health`, normal success same guarantees, `main` inner and outer exception tracebacks on stderr bounded and compact single-line stdout JSON, token absent). Run on Python 3.12 and Python 3.9.
