# Respect LLM device leases

## Why

An interactive chip generation request waited 30.36 seconds on a cold worker that had already been reserved exclusively for over an hour. The host broker correctly refused admission. The attached LLM facade reported an unloaded model without the reservation, making a known refusal look like a load opportunity to the fleet ranker.

## What Changes

Report placement availability for locally brokered LLM workers using the host's read-only lease endpoint. Retain the reservation, existing eligibility checks and dispatch authority.

## Capabilities

### Modified Capabilities

- `harmony-llm-routing` excludes workers whose placement is blocked by their local device lease.

## Impact

The LLM capability path, its bounded lease reader and routing tests. No training, model configuration or lease changes.
