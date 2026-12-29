## Why

The sufficient evidence test in `_plans/decision-ledger.md` also applies to local inference admission. Request elapsed time less queue time used to approximate occupancy. Today that difference can include a wait for a faster peer, network discovery and loading. Replaying it made a three-slot unit appear to run seven requests at once. Rejected requests lack a reliable urgency and estimate.

## What Changes

- Add the actual local admission decision and monotonic slot interval to the serving node's existing demand record.
- Preserve the caller's response, metering, queue order, deadlines, capacity, model and placement unchanged.

## Capabilities

### New Capabilities

### Modified Capabilities

- `inference-demand-log` records local admission and occupancy separately from request time.

## Impact

Only the serving Python queue and demand writer inputs change. Older records remain readable. There is no new admission policy or inference call.
