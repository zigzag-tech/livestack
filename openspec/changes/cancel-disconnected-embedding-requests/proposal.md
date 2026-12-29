## Why

Three chip vector requests stopped waiting after roughly 12 seconds. In each case a routed embedding request starting within 10 milliseconds of the observed start still reported success 23 to 39 seconds later. At the gateway, embedding forwarding waits on the entire upstream POST. At a process node, disconnection is first checked after the worker request is sent. Both waits can consume scarce capacity for a caller that has already left. The timing association is observational, so verify the failure with isolated sockets.

## What Changes

- Stop a forwarded embedding POST or delay on disconnect and close its target socket.
- Stop waiting for process node embedding admission when the downstream disconnects. Account for a simultaneous grant without sending work or leaving its hold.
- Keep refusal behavior, queue bounds, embedding identity, authentication and successful response bytes intact for connected callers.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `harmony-llm-routing` covers the embedding gateway and the process node for the same operation.

## Impact

The affected services are the Harmony LLM gateway and embedding process node. No new wire fields, storage, budgets, devices or model choices. This does not reduce the latency of the original broker operation. Each service can be rolled out independently through its existing drain and verification procedure.
