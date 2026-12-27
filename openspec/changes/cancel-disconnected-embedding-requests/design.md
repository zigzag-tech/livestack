## Context

A chip caller has a bounded ranking deadline and may retire earlier if its evidence changes. Dropping an HTTP client connection does not terminate the ASGI task. The completion route already watches the connection. The separate fleet embedding path and waiting process node can keep forwarding or warming.

## Goals / Non-Goals

End the pending work of a departed embedding caller. Preserve the current policy for connected callers, router model choice, busy handling and shared worker lifecycle. No new alternative provider, synthetic reply, general speech admission change, broker restart or forced eviction.

## Decisions

- After consuming the HTTP body, check the gateway caller before dispatch and during the upstream request. Reuse the existing disconnect primitive. Close a response that collides with cancellation and classify a departure as abandoned. Busy backoff cannot trigger new transfers for a departed caller.
- At the standalone process node, limit cancellation to the embedding POST. Keep the parent request as the owner of a granted hold while waiting for the broker. Join a cancelled acquisition and release a racing grant exactly once as abandoned. Recheck before dispatch. Do not compete for the receive channel during a request body or response stream.
- Preserve ordinary responses and refusals, including when a connected request legitimately takes longer than a chip deadline. A gateway-only change would leave a facade waiting with nobody to read its response. Extending a timeout would retain unnecessary work and miss retirement.
- Use loopback HTTP and a controlled slow admission for the end-to-end regression. Add precise controls for the simultaneous grant boundary and abandonment. Never route fixtures through a live worker.

## Risks / Trade-offs

A disconnect can arrive after dispatch. A completed inference or a shared load already in progress cannot be undone. The change must release only request-owned state, and keep non-embedding routes unaffected. Under delay, bounded disconnect detection trades a small amount of event loop work for earlier release. No admission rule changes.

## Migration Plan

Check focused and surrounding tests, validate the specification and deliver the change through review. Apply only to affected embedding components after normal guard checks. Revert the change independently on each service if connected requests regress.
