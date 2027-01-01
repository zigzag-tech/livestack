## Why

A cold language request can spend its entire wait behind another host request and receive HTTP 503 without reaching the planner or engine. Callers that account for attempts cannot distinguish this from a failed inference. A loopback test reproduces the lost distinction with two requests to a real host queue.

## What Changes

Extend the queue contract from `_plans/yakgrid-engine-units.md` section 4a to the wait before a model is loaded. Its description of the resident queue omits callers that run out of time waiting behind the host queue or an earlier exclusive admission. Keep host authority as defined in `_plans/fleet-broker.md`. Give that branch an explicit refusal code. Pass an exhausted explicit chat wait to the existing structured HTTP 429 handler, keeping the explanation on the broker. Leave grants, ordinary placement refusals, drains and ambiguous errors alone.

## Capabilities

### Modified Capabilities

- `yakgrid-llm-routing` exposes an explicit deadline refusal before engine admission.

## Impact

Only the Python host broker and language facade change. No settings, inference prompts, retries, device selection, ownership or reservation rules change. Older receivers continue to read the original fields. An older broker cannot prove the new outcome.
