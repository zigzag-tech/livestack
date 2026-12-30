## Why

In eleven timed-out single-question classifications, six took a 30-second detour through a cold host. A nominal eight-second load appeared competitive even when another reported resident and the smallest eligible model could not coexist on the same card. The placement inputs described conflicting snapshots. The fleet capacity rule in _plans/fleet-broker.md predates this interaction with classifier finish estimates.

## What Changes

- Treat a known same-card capacity conflict as an unpriced displacement when choosing the first destination of a single-question classification.
- Prefer a feasible cold load over a conflicting one if every host is cold. Keep the host broker in charge of admission.
- Preserve the inputs and reason in the existing placement records per _plans/decision-ledger.md.

## Capabilities

### Modified Capabilities

- `harmony-llm-routing` handles inconsistent residency observations for one-question requests.

## Impact

Only Harmony ranking for this cohort changes. No new model, retry, service endpoint, durable store or deadline. No changes to speech, embeddings or the device lease protocol.
