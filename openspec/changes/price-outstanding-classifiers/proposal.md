## Why

In a burst of slow one-question classifications the requester kept choosing the same saturated worker. Completed service samples excluded the unfinished requests, and paying for the queue alone still made that worker look faster than an available alternative. The fleet queue model in _plans/fleet-broker.md does not capture this observation.

## What Changes

- On a full warm unit, use the age reached by at least two still unanswered warm requests as a conservative floor on the predicted finish of a new single classification.
- Preserve measured queue wait and successful service observations separately. Keep decisions reproducible under _plans/decision-ledger.md.

## Capabilities

### Modified Capabilities

- `harmony-llm-routing` accounts for concurrent outstanding work when predicting classification finish times.

## Impact

Only the request router and deterministic ranking change. No new data store, model, retry path, deadline, admission policy or worker restart.
