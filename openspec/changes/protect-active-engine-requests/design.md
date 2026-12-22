## Context

The LLM queue is the per-unit source for running and waiting counts. The node maintained a separate busy flag and the residence view only counted non-usage leases. The host added in-flight work to queued demand, whose batching protection expires. A request with a short deadline could evict the model executing that work. The device-side check covered explicit leases but missed serving activity.

## Goals / Non-Goals

Protect an engine while one or more requests hold slots. A waiting ticket is demand and can still be deferred. Keep the distinction between engine work and proxy activity, explicit leases and recent usage. No change to how a workload is selected or billed.

## Decisions

Read the protected queue count directly for local decisions. Do not maintain a mirrored counter on acquisition and release paths. Publish a busy unit if its engine is active or it holds an explicit lease. Count active slots on a REST peer even if an older node's busy flag only represents leases. Apply this to each card of a split placement. Use the coordinator's existing manager guard for a final eviction check and return a retryable conflict without freeing the model. A later request still has the existing eviction-generation check before serving. Never hold the queue lock while doing GPU work or making a network call. Keep recent usage and waiting-only queues eligible for idle eviction.

The initial dependency read may cost more than a short quiet period. Start the observation at the first confirmed idle sample. A zero wait budget still refuses a busy facade immediately. The clock for activity refusal is independent of that observation, and a changed service graph still blocks handover. Never count probe latency toward the first idle interval.

A disconnected requester must release queue or drain pressure. The broker's admission counter used an HTTP middleware adapter which wrapped the receive channel with another cancellation point. A nonblocking disconnect probe would exit before reaching the server, leaving queued work in line. Count admissions with pure ASGI middleware. Forward the untouched receive channel through the counter and audit layers. Fence before reading the body and always decrement after completion or cancellation. Verify queued, draining, held and cancelled requests against a real socket alongside callers that stay connected.

## Risks / Trade-offs

Busy protection can delay higher-priority work. Do not protect requests merely waiting or a recent-use lease. Use the existing host drain for exclusive leases. Exercise a two-slot completion, cancellation, idle-only swap and stale eviction plan against the real queue and REST boundary. Compare the original planning decision with the same snapshot and proven activity flags. Do not infer active work from a combined queued count in historical snapshots.

## Migration Plan

No schema migration. Older brokers can read the corrected busy bit and newer brokers can read an old unit's queue. Roll out at guarded service boundaries, never evicting active work to deploy. Verify the active revision and slot visibility. Revert the release pin at an idle boundary to roll back.

## Open Questions

How much background loss remains under pure queue pressure once running work is protected?
