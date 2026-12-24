## Why

While verifying classification queue changes, two ordered tests intermittently lost a speech refusal. A provider can send a reason and close while the router is writing queued audio. A write failure can mask that reason in the route ledger. The existing real-socket test client can also stop before reading the generic response already in its receive buffer.

## What Changes

Finish reading queued upstream frames after a WebSocket write discovers a closed peer. Retain the existing admission, attempt and client disclosure rules. Synchronize the real client and legacy restart checks with socket closure.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `harmony-llm-routing` preserves the provider outcome on the shared router's dictation endpoint.

## Impact

The router, the real WebSocket integration suite and the legacy listener test are affected. There is no change to the speech protocol, retries, engines, queue budgets or production restart guards.
