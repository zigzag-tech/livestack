## Why

Between 14:46:48 and 15:44:59 UTC on December 24 one shared worker recorded 56 refusals and one disconnect for 57 chip calls. Long work occupied much of the engine. Placing more long work on an enlarged engine would leave the same starvation mode. The existing short wait budgets protect users and should stay intact.

## What Changes

- Allow an operator to protect a subset of an engine's real slots for short, bounded text requests.
- Keep one queue with priority, aging, cancellation, deadlines and a last-slot safeguard for interactive work. Honor both limits in placement and admission.
- Require a measured private trial before activating an expanded worker. Existing declarations opt out by default.

## Capabilities

### Modified Capabilities

- `harmony-llm-routing` understands per-request available capacity for declared short response reserves.

## Impact

The worker, router and queue module change. Model selection, request content, caller deadlines and attempt limits stay unchanged. This change neither places a workload nor enables a reserve.
