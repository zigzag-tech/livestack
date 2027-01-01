## Why

A warm chat request performs a synchronous HTTP health check on the event loop, then performs it again when selecting a resident unit. One slow engine can delay replies and cancellation for unrelated callers.

## What Changes

Complete the queue isolation in section 4 of `_plans/yakgrid-engine-units.md`. The plan describes asynchronous waits for capacity but misses engine readiness before admission. Move that check off the loop and share the in-progress observation for overlapping calls. Confirm the same resident is still available before use.

## Capabilities

### Modified Capabilities

- `yakgrid-llm-routing` keeps warm engine readiness from blocking unrelated requests.

## Impact

The serving facade and its integration tests change. No settings, new service, weights, credential transfer, persistent data or extra routing attempts are required.
