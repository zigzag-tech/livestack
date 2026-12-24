## 1. Bound and explain predicted service

- [x] 1.1 Add the duration window and verify exact grouping, nearest rank, expiry, caps, malformed inputs and sparse evidence. Verify the price record distinguishes missing speed from a measured price.
- [x] 1.2 Feed complete replies through the proxy and compare dry-run pricing with admission. Verify the local demand ledger, unmodified wire body, no learning on refusal or disconnect, and hard queue deadlines.

## 2. Check the result

- [x] 2.1 Replay chronological service measurements against the token estimate. Record error and threshold crossings in the design and verify that route and demand records can be joined without conversation content.
- [x] 2.2 Verify routing, lifetime, queue and demand tests and validate the delta. Record the exact checks and any missing ledger evidence.
- [ ] 2.3 Verify a guarded rollout and read back live demand prices, admission and delivery outcomes. Archive after deployment evidence.
