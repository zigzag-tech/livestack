## Context

An output token can be cheap even when classification takes tens of seconds. A recent median may accurately describe successful calls while a burst is still outstanding. One long call alone is weak evidence of a capacity problem.

## Goals / Non-Goals

Improve initial placement during sustained contention. Preserve the service cohort, caller queue budget, model and region policy, cold eligibility and normal retry rules. Leave general chat, multi-question work, speech and embeddings unchanged.

## Decisions

- The requester owns transient observations in its existing bounded sends table. At a warm first send retain only a device, unit and measured revision identity alongside the existing target, timing and a reference to the attempt receipts. A receipt ends the observation even if downstream streaming continues. Reject ambiguity, moved attempts, expired rows and unmatched revisions.
- For a new single classification take the second oldest age over five seconds, capped at sixty seconds. Two requests provide corroboration. Five seconds is the existing ceiling for healthy measured service and the cap limits the effect of exceptional stalls. This is a prediction heuristic, not a guarantee about the next completion.
- Replace any remote copy of this signal on the request view. Keep it on the copied node even when the sampled queue already includes the outstanding work. Only increase a measured finish on a warm saturated unit. Do not add elapsed time to queue or service.
- Existing placement ledger owns durable replay. Store the bounded scalar with node facts and expose applied adjustments on target receipts linked by the existing problem id. No request bodies, new identifiers or per-send history cross that boundary.

## Risks / Trade-offs

Long prompts could coincide without a real slowdown. Suppress the adjustment with a free slot and re-evaluate every request. Compare against a later time window before expanding. If the comparison worsens, revert to the previous router revision through the normal guarded activation.
