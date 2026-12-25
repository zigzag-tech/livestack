## Why

A small answer often finishes long before its allowed output limit. Harmony currently prices every occupied slot at that limit divided by measured speed. On a slow unit this can quote over a minute for a short chip response. Other requests lose admission even when their deadline would permit useful work.

The per-unit admission design in `_plans/harmony-engine-units.md` describes a bounded FIFO and depth. The active queue now has urgency classes and predicted wait admission, and that record does not account for the gap between permitted and actual service time.

## What Changes

- Correct severe overestimates on short, single, non-streaming replies using recent completed service durations for the exact unit and output limit.
- Account for prompt and prefill cost when one-token classifier requests are severely underpriced. Keep them separate from ordinary chat.
- Expose the same pricing evidence on local route explanations and the serving node's bounded demand records.
- Retain all existing admission, cancellation, dispatch, and scheduling rules.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `harmony-llm-routing` changes the service time charged to a local batch slot.

## Impact

The change affects the Python LLM serving node. It does not alter model selection requirements, request payloads, generated content, or the worker and router wire contract. A new serving process has no measured duration history. No training data or additional stored user information is required.
