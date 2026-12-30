## Why

The observer described in `_plans/fleet-broker.md` sections 1 and 2 now has clients that depend on its answer to reach the model. The early renewal policy only checks at the start of the view. A December 30 read took 10.03 seconds and ended with 43 fresh peers reporting pending capability. All three reachable embedding nodes and both language nodes disappeared together. The next measurement found them ready. Phone visits with verified conversation context received HTTP 503.

## What Changes

Let the existing observer keep track of the next renewal while slower descriptors are in flight. Preserve the six-read cap, single owner, strict expiry and fresh failure semantics. Test with real local facades that become due mid-read. Limit the first reader’s wait for descriptors as well. A slow scan can exceed the public router’s 20-second deadline.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `harmony-llm-routing` — a slow set of descriptors cannot postpone an independently due renewal to the next view.

## Impact

Only the observer schedules reads differently. No model aliases, admission changes, alternate serving paths or persistence. Validate on loopback, release through the broker process and measure named failures and displays again.
