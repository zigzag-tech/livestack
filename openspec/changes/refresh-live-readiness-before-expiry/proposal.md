## Why

A request lost all four matching vector workers twice within 28 seconds of observation. Their memberships were fresh. All four readiness checks were pending at the same time. A router caching one such view sees no qualifying worker until its next refresh. A model response then has no features for ranking.

## What Changes

- Refresh a current positive readiness descriptor shortly before its original deadline on the observe-only broker.
- Preserve the original hard expiry, roster checks, immediate failure reporting and shared read bound.
- Exercise overlapping views through real HTTP peers and measure the deployed effect separately from user outcomes.

## Impact

The change affects observation scheduling on active, measured peers. No contract, model, inference routing requirement or host admission policy changes. Healthy descriptors can be read up to 1.5 times as often under continuous demand.
