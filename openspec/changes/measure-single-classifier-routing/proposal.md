## Why

The router can price a one-question classification at a tenth of a second while its model processes a large prompt. In a two-hour observation several decisions took the entire 50-second caller deadline. A further defect breaks attribution. When the classifier calls its own chat endpoint, the inner request loses both the routing contract and the first request ID. A worker can then select another target after placement.

This realizes the as-of evidence and explanatory ranking requirements of `_plans/decision-ledger.md`. Token counts alone leave out information the queue already measures. The ledger also assumes a request is identifiable across hops, which the classifier adapter has not preserved.

## What Changes

- Preserve placement authority and request identity across classifier chat calls, including explicit stale-route refusals.
- Publish a bounded classification duration from the existing local service history. Use it in measured completion estimates for one-question classification only. Leave question count, payload, regions, permissions, model, routing eligibility and queue limits intact.
- Carry the evidence into routing receipts, the recorded placement problem and the waiting-time correction for sends newer than a worker sample.

## Impact

The worker, request router and default decision replay share the same pricing contract. No new service, provider, request, retry or durable data source. An unmeasured worker has no new timing evidence.
