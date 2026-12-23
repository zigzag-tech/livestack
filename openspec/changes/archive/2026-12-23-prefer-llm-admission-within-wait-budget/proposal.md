## Why

A recent development investigation found many background generation requests refused for capacity. The route record calls a returned HTTP 429 an OK attempt. Its finish estimate is a single number, so an operator cannot distinguish a long decode from an excessive queue. In a six-hour sample, 13 requests favored a worker with more than 30 seconds left in the estimate after subtracting decode time. Another warm worker had less than 10 seconds left. Eight of the chosen requests were refused and five succeeded. These estimates include first-token work and are insufficient to infer that the other worker had room.

## What changes

Propagate a caller's explicit JSON wait allowance through the LLM router and replayable placement problem. When choosing among measured warm models, make a proven free slot preferable to an otherwise faster model whose measured queue would exceed the allowance. Record the queue and service figures separately and preserve an upstream refusal as a refusal. An estimate never grants a slot. The serving broker retains enforcement.

## Capabilities

### Modified Capabilities

- `harmony-llm-routing` covers first placement and the receipt.

## Impact

Changes request placement for LLM calls with an explicit wait bound only. No change to urgency, trial isolation, authorizations, region, attempt count, cold load policy, waiting time, inference, credentials or client behavior.
