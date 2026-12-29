## Why

A short background request can be refused even when two engine slots open within its budget. In four separate chip requests the serving queue could see the actual running jobs but priced them at their full decode limits. Other callers had filled the worker since its router sample.

This realizes the engine-independent admission boundary in `_plans/harmony-engine-units.md` and the evidence requirement in `_plans/decision-ledger.md`. The design predates bounded text admission and measured short response costs. Unused output allowance still counts as service to come for long jobs.

## What Changes

- Measure how long local occupied slots actually take. Compare the elapsed part of an active slot only with prior observations that lasted at least that long.
- Apply a conservative correction only to an otherwise refused, validated short background request with no waiters ahead. Keep the queue deadline, priority, interactive reserve, engine slots, caller budget and attempt count.
- Record the estimate comparison with the local demand outcome. Verify refusal as well as success.

## Capabilities

### Modified Capabilities

- `harmony-llm-routing` gains a local queue admission estimate for bounded waits.

## Impact

The worker owns a fixed amount of transient timing state. Placement, model, authorization, caller payloads and the number of request attempts stay unchanged. No additional network or disk operations on the admission path.
