# Why

On 22 December guarded restarts to repair abandoned chip requests could not finish. During a single 450 second wait the short-context host accepted 70 new requests and the long-context host accepted 15 during its own wait. The broker had fenced model loads. Calls to an already hot unit went straight to its queue.

## What Changes

Extend the host authority in `_plans/fleet-broker.md` to the boundary where a serving node admits work onto a resident unit. The plan predates the warm queue and only describes admission for placement. Honor existing node and unit drains there and join a refusal to the existing broker record as required by `_plans/decision-ledger.md`. Preserve all tickets already admitted.

## Impact

Changes the Harmony LLM serving facade and its drain tests. A fenced request sees a temporary, named refusal with the broker drain ID and retry interval. No change to model selection or to restart safety checks.
