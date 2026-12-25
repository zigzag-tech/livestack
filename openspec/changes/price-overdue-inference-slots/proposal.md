# Price occupied inference slots after a missed estimate

## Why

The placement and evidence goals of `_plans/fleet-broker.md` and `_plans/decision-ledger.md` require the decision to account for occupied capacity. The queue model described in HARMONY.md treats an active slot with a missed expected end as immediately usable. Three consecutive requests therefore went to the same saturated worker at estimated finish times of 20.9, 11.0 and 11.0 seconds while another warm worker was available. All three reached the 30-second admission deadline.

## What Changes

- Price elapsed work when the prediction for an occupied slot has already passed.
- Account for an outstanding send that the latest fleet sample has not observed.
- Verify selection, quote and admission boundaries with local HTTP peers and bounded chronological service-time analysis.

## Capabilities

### Modified Capabilities

- `harmony-llm-routing` prices current occupancy consistently after a service estimate expires.

## Impact

The node queue and router estimate. No new provider, capacity, retries, persistence, caller credentials, scheduling priority, request payload, deadline or routing contract version.
