# Design

## Context

The ranker already excludes rows with device_busy. The local lease authority exposes the active set directly. The LLM facade needs that observation even when no model is resident.

## Goals and non-goals

Do not spend a deadline waiting on a known exclusive reservation. Keep the authoritative admission, queue limits, request policy, restart guards and leases unchanged. No polling daemon or new route is needed.

## Decisions

1. Use only the explicitly configured first local loopback broker for LLM nodes. Never ask the aggregate fleet for a capability dependency. Bound bytes, wall time, concurrency and freshness. Reuse the validated host reader. Coalesce simultaneous capability reads and expose a named unavailable state when the read cannot be verified.
2. An active drain, exclusive lease or expired drain on the whole candidate set prevents placement. Other cards cannot block the node. Preserve residency and all server load counters for restart safety. Do not publish lease identities, holder information or error text.
3. Use the existing device_busy field for the ranker. The host broker continues enforcing admissions after the capability observation. A healthy read after release clears the hold.

## Risks and mitigation

A slow local authority could delay discovery. Use a single short read per node, coalesce and expire results. Test a stalled endpoint, failures, concurrent calls, state changes, cross-device isolation, a resident unit and an empty worker. Deployment follows guarded LLM activation, with no changes to speech or embedding services.

## Rollout and rollback

Ship through the normal review path. Verify capability and actual routed attempts after activation. Restore the prior release through the same guard for a regression.
