## Context

A receipt of a live descriptor is valid for 15 seconds by default. A measured peer with an affirmative descriptor can renew during the last five. A view can spend ten seconds or more waiting on missing peers. The existing owner computes eligibility at one instant and blocks subsequent refresh owners until every read completes. Direct worker checks can all succeed while the published view simultaneously has no ready providers.

## Goals / Non-Goals

Keep real evidence available across overlapping views without treating age, failure or membership as evidence of service. Keep host brokers, model choice, routing policy, leases and worker guards unchanged.

## Decisions

- Keep one owner and six bounded in-flight reads. Snapshot peer registrations and the finite set of eligible reads. When older observations will enter the existing renewal window during a slow read, leave capacity to renew those peers. A newly due active observation takes precedence over unsent missing peers. A 74-peer loopback run showed that taking only the first renewal lost all 48 reachable workers during five waves of timeouts. Reconsider a successful observation at its next real deadline while unrelated original work is outstanding. A new renewal needs new demand from a reader after that success. Overlap coalesces into a last-read time, without storing callers. Only positive, fresh, measured peers qualify. One deadline per peer, one issued read per peer per eligibility period, no repeated negative checks. Reserve capacity only close to a deadline and allow at least one original request to progress. Never use renewal work to keep the queue open. Stop when the current round drains. An idle view never waits for a future deadline.
- Recheck registration, active proof, lead and original expiry. Only the owner publishes completed results. Overlapping callers never issue duplicates and cannot wait for their own response. Keep failure and negative observations subject to their full lifetime. A successful read that has expired still cannot serve.
- The observer owns ephemeral descriptors and membership keyed by the existing peer address and registration identity. Service identity, ledger ids, per-request route facts and the durable host ledger remain unchanged. Each request uses the original authority and ranking. No timer runs between views.
- Give the initiating reader a four-second budget for cached descriptors, shorter than one public refresh period. Keep exactly one scan and at most six probes running until the original work drains. A partial reply contains named pending rows and the original timestamps. No other caller starts a scan before it finishes. The reader that observes a failed coordinator must surface it. Do not detach uncached reads, which have no later consumer. Residence and initial registration stay under their original locks and checks.
- Keep measurement separate from application success. Compare eligible workers, readiness gaps and spend on loopback. Confirm the installed revision and real chip outcomes independently.

## Risks / Trade-offs

Reserving a worker can make a large group of silent peers take longer. Measure the upper bound and the busy period under a mix of ready and absent peers. A genuinely silent healthy worker must still time out. A different registration, failed observation or expired descriptor is never positive evidence.

## Rollout and rollback

Use an isolated peer set first. Verify compatibility with the installed observer and existing host policy. Use the normal broker release procedure and verify real reads including failures. If a release cannot be safely admitted, keep it staged. Roll back to the prior verified observer release if readiness or service degrades.
