## Why

A regional router can receive a response, immediately reuse its connection and lose the next request before the worker reads it. The router starts its idle clock after it reads a reply. The worker starts its clock when it finishes sending. Delay in both directions counts against the worker.

## What Changes

Complete the serving boundary in section 4 of `_plans/yakgrid-engine-units.md`. Its discussion of a responsive facade omits idle HTTP connections between calls. Give a pooled connection enough time for a delayed round trip and keep its idle lifetime finite.

## Capabilities

### Modified Capabilities

- `yakgrid-llm-routing` bounds cross-request idle time on a serving node.

## Impact

Only the language worker HTTP listener changes behavior. The router pool, active request deadlines, quiet-stop limit, admission, model choice and retry rules stay the same.
