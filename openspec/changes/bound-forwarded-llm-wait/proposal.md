## Why

A production chip request waited 21.071 seconds across two cold admission refusals even though its explicit wait allowance was ten seconds. The forwarder sends the same wait to each receiver. Extra waiting after a refusal consumes the caller's time for getting a useful result and can trigger more contention.

## What Changes

Track a single allowance for pre-response dispatch attempts by the public router and the node forwarder. Retain the existing choice of endpoints, retry limits, urgency, single-delivery contract and demand accounting. Do not introduce a load path, spare, model or retry.

## Capabilities

### Modified Capabilities

- `harmony-llm-routing` governs the explicit queue allowance across pre-response attempts.

## Impact

Only language-model routing with an explicit positive wait. Unrelated services, immediate-only calls, default allowances and already accepted inference are unchanged.
