# Proposal

## Why

Four interactive chip generations received HTTP 503 on December 23 even though routing had a recent view. All four had zero attempts. One or more model servers had aged into the suspect state, and several observation cycles moved more than 30 peers into that state in the same second. The fleet broker probes each eligible server sequentially. Slow or unreachable peers delay the next proof of life for unrelated, responsive servers.

## What Changes

- Let the observe-only fleet broker take a bounded number of independent residence readings concurrently.
- Record membership and probe cost when each reading completes, with no synthetic liveness. Keep deterministic alias selection and placement accounting.
- Retain host broker behavior, eligibility, access controls and all timeout and retry limits. Add no new model, credential, routing path or capacity claim.

## Impact

The change is limited to the observation path. Verify with independent loopback servers, including degraded and duplicate nodes. Compare eligibility gaps and no-target refusals on ordinary traffic after rollout.
