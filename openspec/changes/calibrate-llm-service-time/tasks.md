## 1. Bound and explain predicted service

- [x] 1.1 Add the duration window and verify exact grouping, nearest rank, expiry, caps, malformed inputs and sparse evidence. Verify the price record distinguishes missing speed from a measured price.
- [x] 1.2 Feed complete replies through the proxy and compare dry-run pricing with admission. Verify the local demand ledger, unmodified wire body, no learning on refusal or disconnect, and hard queue deadlines.

## 2. Check the result

- [x] 2.1 Replay chronological service measurements against the token estimate. Record error and threshold crossings in the design and verify that route and demand records can be joined without conversation content.
- [x] 2.2 Verify routing, lifetime, queue and demand tests and validate the delta. Record the exact checks and any missing ledger evidence.
- [ ] 2.3 Verify a guarded rollout and read back live demand prices, admission and delivery outcomes. Archive after deployment evidence.

## 3. Account for prompt work in one-token classifications

- [x] 3.1 Freeze the lower-bound rule and compare causal service and next-slot errors in a later hour, including censored work.
- [x] 3.2 Separate classifier measurements, cap their median contribution and verify eligibility, expiration, explanation, actual admission and demand records.
- [x] 3.3 Validate the delta and exercise the queue, serving, routing and ledger suites.
- [ ] 3.4 Inspect the observed charge, refusals and timing after guarded activation.

The original implementation failed both new controls, including the charge in the local explanation after 12 real proxy responses. All 48 focused checks passed after the change. The ordered wider run also found a separate race between an upstream speech close and queued audio, and a premature legacy socket check. With those corrected in pull request 61, the combined tree passed 541 tests and 13 subtests on an isolated Linux worker. All 22 specs and the delta validated. These checks do not measure live admission.
