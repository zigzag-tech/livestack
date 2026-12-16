# Tasks

- [x] 1.1 Reconcile cleanup documentation against placement and the existing abandoned-worker ledger replay.
- [x] 1.2 Verify the finite model, liveness, witness and named mutants with TLC. No live ledger writes.
- [x] 1.3 Replay lost responses, fencing, handler pinning, restart and cancellation with pytest and temporary authority ledgers.
- [x] 1.4 Validate the linked OpenSpec and record bounded check evidence. No production ledger writes.
- [x] 1.5 Replay two paths and a lost receipt against the isolated HTTP store. Verify the authoritative ledger retains only the original and replacement attempts.
- [x] 1.6 Replay replacement completion over an authenticated private Meshlink tunnel with a missing worker credential control.

## Isolated verification on 27e0319d plus this change

Use the adjacent HarmonyAttempt manifest to select TLC cases. With Benchday's tracked TLC 2026.04.06.192533 (SHA-256 d599c82c85795be7f3538c3e5823fe92d7c7ee4ebbf2063d0f08b8915e495ca0), one worker and 128 MiB heap, both fixed and fair checks reached 56 distinct states. The witness reached replacement, prolonged silence, cleanup and receipt replay. Six mutants each exited 12 with their declared invariant. Use a temporary copy so counterexample traces are discarded.

Run from node-py with its development dependencies installed.

```sh
python -m pytest -q tests/test_workload_handler_registry.py tests/test_workload_store.py -k 'infrastructure_retry_keeps or expiry_fences or cancel_fences or cleanup_hold or released_hold or default_submission'
```

Seven cases passed against temporary HTTP and SQLite authorities. The partition variant replays revocation, default change, replacement, stale result, success, restart, receipt replay and wrong digest. Store cases cover capacity and cleanup debt on sibling workers and a cancellation followed by stale success. The handler selection case checks wrong-release rejection. These are selected schedule replays. They do not establish conformance for arbitrary traces.

Pilot 5.1 adds two real loopback sockets to the partition variant. The relay returned 502 after the authority consumed the request. A direct read established success before retry. Reopening the store and sending the same receipt directly recovered the result without creating a third attempt. The seven pilot cases and the existing lost-acknowledgement transfer case passed. The route fixture operates at HTTP level. Native Meshlink cutover is a separate consumer check.

## Meshlink replay

Run the registry's `mesh` variant with the sibling Meshlink test dependencies and `MESHLINK_REPO` pointed at the checkout. A skip means missing evidence. The isolated run used the b7d9cb6 relay and outbound Python sources with the installed route binding (the route core source differs only in a documentation link). The real relay verified the attachment and caller capability. The same worker completion without a worker credential reached the private authority and returned 401. The authenticated POST committed with 200, the fault proxy replaced its reply with 502, and the direct retry retrieved the same result. There were exactly two attempts. The previous worker was fenced before and after commit.

Only the test connector targets the private workload authority. Production MeshPeer serves the node facade, while the workload client uses HTTP. This verifies a deliberately switched path in isolation and makes no claim about automatic live cutover.

The isolated registry, relay, rotation, mixed roster and lost-acknowledgement chunk checks passed (35 tests with no skips). The Harmony TLC run passed all nine cases at L2. Rotation previously left a replacement attachment open on teardown. The fixture now stops the current attachment and drains newly scheduled socket closes before its event loop shuts down.
