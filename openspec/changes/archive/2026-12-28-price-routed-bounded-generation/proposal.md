## Why

The fleet can route a short response to a slower worker when its estimate assumes every response uses the entire output allowance. On December 28 a worker quoting 6.5 seconds at the median occupied a slot for 584 ms at the median across 167 priced warm chip requests. Another quoted roughly nine seconds during several calls that reached the client deadline. The broker design in `_plans/fleet-broker.md` describes the shared ranking. Its load discussion predates the separate measurements for short routed work. This change also extends the evidence required by `_plans/decision-ledger.md`.

## What Changes

- Measure elapsed service for the existing bounded, nonstreaming text contract at the observed 200-token limit. Learn only from completed local warm requests sent by a router.
- Publish a bounded per-unit observation and use it only in an existing warm finish-time comparison for the matching text shape and output limit.
- Keep route and decision explanations replayable. Preserve admission, wait budgets, urgency, requirement checks, available hardware, retry limits and all other request classes.
- Evaluate estimates on later arrivals separately from the earlier diagnosis. Count actual service, refusals and cancellations separately.

## Capabilities

### New Capabilities

### Modified Capabilities

- `harmony-llm-routing` gains evidence and eligibility requirements for a measured service estimate on bounded warm generation.

## Impact

The LLM node, ranking library, queue view and requester router share this change. There is no new caller option, body storage, identity storage, prompt logging or new inference. Older readers ignore the observation and an older emitter has none to offer. Only a guarded rollout can use new estimates.
