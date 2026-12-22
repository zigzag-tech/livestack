## Context

The engine counter starts at load or dispatch. An HTTP request can already be waiting on the broker, including between a refusal for insufficient host RAM and its next admission. An empty engine queue and a zero admission count for named kinds can both be accurate then. On December 22, two cold calls encountered closed connections during an apparently idle handover and the regional router ultimately reported HTTP 429.

## Goals / Non-Goals

Cover the whole request lifetime without charging a waiting request as an occupied engine slot. Keep the normal execution and routing contracts. No change to placement, no synthetic responses and no global claim on other devices.

## Decisions

Use an ASGI counter around the serving endpoints. Forward the original receive and send callables so disconnects remain observable. Decrement exactly once after the response, including disconnects and exceptions. The resulting scalar counts HTTP calls, which include inner classifier calls. It participates only in drain decisions. Engine occupancy continues to drive scheduling. Publish open requests in the readiness load and health observations. The node and broker guards treat malformed evidence as a blocker.

Check the durable node fence before a cold call enters the placement path. Record a refusal with the request ID, drain ID and status through the existing bounded demand ledger, as specified by `_plans/decision-ledger.md`. Existing admitted tickets, explicit unit fences and authenticated classifier behavior keep their contracts.

The host broker alone owns the durable drain record. The node reads the same snapshot, keyed by advertised URL. Older local LLM services lack the request counter. For the one-time upgrade check the local listener's live transport connections for the quiet interval. Include established and pending accepted traffic, exclude sockets already in TIME_WAIT and the listening socket itself. Unknown activity is a refusal. Do not use TCP state to infer model progress or authorization.

## Risks / Trade-offs

Long-lived idle keep-alive connections can postpone a legacy upgrade. A new connection can arrive during service manager dispatch. Keep the fence up through readiness, refuse a changed identity, and report any overlap. Calls racing a drain can receive a named deferral. No content or identity is included in the new counters.

## Migration Plan

Verify cancellation, exceptions, slow placement and release using a local HTTP server. Run the upgraded guard against the installed service before activation. Apply only to a drained service at a verified idle boundary and verify counters after activation. Roll back at the same safe boundary.

## Open Questions

How much of observed contention remains when the held GPUs are available?
