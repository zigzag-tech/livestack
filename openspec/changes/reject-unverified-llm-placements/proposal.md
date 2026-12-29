## Why

Three cold chip-generation requests received an HTTP 503 after more than 30 seconds each. The router reported no load evidence, including on a machine that was continuously reserved across the request. A fleet observer can still describe supported models from residence while its capability read is pending or failed. The ranker can then turn this lack of evidence into permission to attempt a cold load.

## What Changes

* Exclude explicit observer capability gaps from eligible LLM targets, with the reason on the routing record.
* Preserve normal handling of unloaded nodes with a completed report, including older nodes that publish no load estimate.
* Prove exclusions and recovery with the observer and ranker together.

## Impact

Affects the shared LLM selector in the public router and node routing library. No model, queue, lease, readiness lifetime, disclosure, retry or admission change. A request with no verified target may fail promptly. A healthy model remains necessary for generation.
