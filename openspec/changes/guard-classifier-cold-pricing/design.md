## Context

A worker reported no ready model even though its older unit snapshot still listed the requested model. The same card had a competing 21 GiB resident. Its 24 GiB capacity could not support that resident alongside the requested 19.46 GiB model. Other decisions observed 23.6 GiB free at the same time as a conflicting resident. A request that needs a tenant to leave cannot rely on a measured clean start alone.

## Decisions

- Compare the smallest valid, requirement-compatible footprint with individual different resident units on the same host and exact device. A single resident that cannot coexist is sufficient. Never sum published footprints across facades. Duplicate reports, a different card and the requested unit itself provide no evidence of contention.
- Apply the comparison only to a cold LLM placement for an explicit single classifier question with one expected token. A conflict cannot justify racing ahead of a warm option on predicted load time. In an all-cold choice prefer measured free room without that conflict. Missing evidence alone creates no penalty. If there is no better option, retain the ordinary admission path.
- Keep the problem ID and the router-owned bounded placement ledger. It already records request shape, node capacity, matching footprints, co-residents and ranking reasons. Keep the compact co-resident facts sufficient for exact default replay. The host broker continues to own the separate admission decision. No new remote reads, persistent counters or request contents.

## Risks and validation

A snapshot can outlive a release. A conflict influences order and price only, never availability. Test mixed and all-cold route selection through the real router, replay, positive and negative controls. Compare original and candidate decisions from prior scoped traffic without executing historical requests. A changed choice does not prove that the new destination would have succeeded.

## Rollout

Use a guarded router-only activation. Compare request-level later outcomes, including refusals and disconnects. Leave worker and lease management untouched.
