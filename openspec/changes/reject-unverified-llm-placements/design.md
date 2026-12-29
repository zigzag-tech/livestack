## Evidence

Between 12:21 and 12:36 UTC on December 29, three scoped requests forwarded to a cold target without load measurements. One target's exclusive reservation was active throughout that request. Nearby decisions explicitly filtered that same device as reserved. Another decision around 13:06 retained a cold candidate with a pending capability report behind a busy warm candidate. Selection rewrites the winning cold reason, so no-load records alone do not identify the original observation. Reproduce the mechanism independently.

## Decision

Keep successful residence and failed readiness as separate facts. After membership and reservation checks, reject the observer's three explicit negative status codes in LLM ranking before any cold or warm collection. Keep each code visible to the caller. Preserve the existing path for a successful descriptor that reports no resident model. Do not infer a failure from missing load estimates, missing optional attributes or a negative ready bit alone. A subsequent successful descriptor becomes eligible without extra cache state.

## Bounds and recovery

One constant-time check per candidate. No additional network or storage. Do not change probe cadence, extend stale descriptors, re-route around reservations, or supply a substitute action. Exercise pending, failure, release, retained residence and cold controls. Verify the guarded requester update against the prior release and inspect only scoped post-release metadata. Revert the selector change through the same guarded release if healthy targets are lost.
