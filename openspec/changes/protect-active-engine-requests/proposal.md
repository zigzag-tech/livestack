## Why

On December 22 the residence view reported an idle Qwen endpoint and benchmark peer despite three and one running requests in an observed sample. At 21:24:05 UTC a competing two-card workload caused both units to be evicted. One development prediction failed with HTTP 503. The decision snapshot combined waiting and running counts, so the exact running counts at eviction are unknown. The scheduling rule already reserves eviction for idle units.

## What Changes

- Derive local serving activity from the unit's actual occupied queue slots and publish it alongside explicit consumer leases.
- Protect active work in the broker's placement view and at the node when an earlier eviction plan reaches a newly active unit.
- Preserve socket cancellation through broker admission accounting and take the full idle observation before a linked service handover.
- Retain waiting demand, queue caps, existing priorities, drain rules and release after the last slot. No alternative model or response.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `harmony-engine-units` — protect admitted work through the last occupied slot.

## Impact

The LLM node, residence endpoint, local coordinator and REST peer planner input. A higher-priority job can wait for a serving slot to finish. No persistent state, new endpoints or authentication changes.
