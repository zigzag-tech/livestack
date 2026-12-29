## Why

Snapshot retention runs under the broker's plan lock. A single slow directory scan can hold up unrelated admissions beyond their request deadlines, even if the sweep runs only once per minute. A blocked-scan reproduction with two admissions also blocks replay of the first decision.

This realizes the storage obligation in `_plans/decision-ledger.md` §6. The original inventory predates replay snapshots. The current store limits the frequency of scans but still traverses the whole directory on a caller's thread.

## What Changes

- Keep writing or touching the content-addressed plan input before recording the ledger decision.
- Transfer the existing retention sweep to one bounded worker per broker store. Coalesce overlapping requests and retain the byte, count and configured age limits.
- Protect a concurrently reused snapshot and report cleanup failures separately from failed writes. Keep standalone composition and replay semantics.

## Capabilities

### Modified Capabilities

- `unit-composition` keeps replayable plan evidence without a synchronous directory sweep in admission.

## Impact

Only the local snapshot writer, cleanup and coverage change. There is no change to placement, reservation, deadline, inference model, score or ledger format. Deployment requires a guarded broker update.
