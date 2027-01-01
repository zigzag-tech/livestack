## Context

The engine owns readiness and its HTTP timeout. The facade owns local residency, eviction counters, queue slots and per-request demand records. A blocking health check during async dispatch can stall all these callers. Yielding during a check also makes concurrent eviction or disconnect possible.

## Goals / Non-Goals

Keep warm-only delivery, queue limits, drain semantics, model selection, request IDs and demand outcomes intact. Discard completed observations and reject stale results. Cold placement and engine-specific readiness contracts stay independent.

## Decisions

Check each eligible resident at most once during warm selection. Run the synchronous engine readiness method on the existing executor. Share in-progress reads within one event loop and unit, remove each entry at completion and reject results across a change of resident. Never share caller state, waiting tickets or demand data. A disconnected reader relinquishes only its own interest. No queue slot is reserved while probing.

Check the current resident and eviction counter after the read and again when acquiring the unit under the device lock. A warm route that loses the unit receives the existing stale-route response. Never send it to the host planner to replace a missing unit. Existing guards check drains and account for all acquired resources.

## Risks / Trade-offs

A standalone check takes its normal time. Overlapping callers share one observation, so a negative answer can reach multiple callers. Only an unfinished observation can be shared. Preserve the engine timeout and the same model and placement policy. Use the normal guarded language-node rollout and rollback. Record the actual runtime revision separately from repository evidence.
