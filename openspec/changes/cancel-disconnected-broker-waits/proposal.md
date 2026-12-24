## Why

A chat request on a cold node ended as HTTP 499 after 266.6 seconds of waiting. The engine queue and outbound inference honor disconnects. An earlier blocking admission and the delay before another attempt have no such signal. The broker can keep a dead request ahead of a live one even though its own disconnect handling works.

## What Changes

Propagate disconnects through nonexclusive LLM admission, retry delays and re-admission. Report a single abandoned request with elapsed queue time. Avoid a new attempt, load or generation when cancellation wins.

## Capabilities

### New Capabilities

### Modified Capabilities

- `harmony-llm-routing` requires placement to release the broker connection when its completion caller departs.

## Impact

The Python client exposes the existing transport cancellation handle for ordinary admission. Chat and completion requests use it at the node. No alternate target, model, wait increase or lease protocol change.
