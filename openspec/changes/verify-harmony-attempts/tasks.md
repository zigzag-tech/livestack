# Tasks

- [x] 1.1 Reconcile cleanup documentation against placement and the existing abandoned-worker ledger replay.
- [x] 1.2 Verify the finite model, liveness, witness and named mutants with TLC. No live ledger writes.
- [x] 1.3 Replay lost responses, fencing, handler pinning, restart and cancellation with pytest and temporary authority ledgers.
- [x] 1.4 Validate the linked OpenSpec and record bounded check evidence. No production ledger writes.
- [x] 1.5 Replay two paths and a lost receipt against the isolated HTTP store. Verify the authoritative ledger retains only the original and replacement attempts.

## Isolated verification on 27e0319d plus this change

Use the adjacent HarmonyAttempt manifest to select TLC cases. With Benchday's tracked TLC 2026.04.06.192533 (SHA-256 d599c82c85795be7f3538c3e5823fe92d7c7ee4ebbf2063d0f08b8915e495ca0), one worker and 128 MiB heap, both fixed and fair checks reached 56 distinct states. The witness reached replacement, prolonged silence, cleanup and receipt replay. Six mutants each exited 12 with their declared invariant. Use a temporary copy so counterexample traces are discarded.

Run from node-py with its development dependencies installed.

```sh
python -m pytest -q tests/test_workload_handler_registry.py tests/test_workload_store.py -k 'infrastructure_retry_keeps or expiry_fences or cancel_fences or cleanup_hold or released_hold or default_submission'
```

Seven cases passed against temporary HTTP and SQLite authorities. The partition variant replays revocation, default change, replacement, stale result, success, restart, receipt replay and wrong digest. Store cases cover capacity and cleanup debt on sibling workers and a cancellation followed by stale success. The handler selection case checks wrong-release rejection. These are selected schedule replays. They do not establish conformance for arbitrary traces.

Pilot 5.1 adds two real loopback sockets to the partition variant. The relay returned 502 after the authority consumed the request. A direct read established success before retry. Reopening the store and sending the same receipt directly recovered the result without creating a third attempt. The seven pilot cases and the existing lost-acknowledgement transfer case passed. The route fixture operates at HTTP level. Native Meshlink cutover is a separate consumer check.
