## Why

A restarted observer received dynamic registrations after its first inventory. A router accepted the view with no serving language unit and refused an otherwise answerable request. Probing a known roster cannot prove that missing registrations have arrived.

## What Changes

- Give observe-only listeners an explicit, optional set of service classes required for initial publication.
- During one registration interval identify an incomplete cold view as pending. Use only freshly measured readiness and units from the same view.
- Bound the interval and surface a missed deadline alongside the actual inventory. Preserve normal operation after startup.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `harmony-llm-routing` gains a condition on first publication during observer handover.

## Impact

The change applies to the discovery endpoint of a configured observer. Admission, plan construction, membership, routing targets and the readiness lifetime remain unchanged.
