## 1. Isolate the timing gap

- [x] 1.1 Reproduce synchronized loss with real HTTP descriptors, active membership and overlapping reads.
- [x] 1.2 Check early probe failure, stalled expiry, non-ready peers, unchanged placement brokers and the shared I/O bound.

## 2. Renew current proofs

- [x] 2.1 Separate early scheduling from the hard eligibility deadline. Preserve registration and failure handling.
- [x] 2.2 Run the isolated observer, routing and membership checks and validate the specification.

## 3. Measure

- [ ] 3.1 Verify the observer revision and an equivalent readiness observation period after rollout. Separate missing features, actual ranking and visible outcomes.

The original 13 loopback checks passed. Five new checks failed on the original implementation, including all four peers postponing renewal until the original hard expiry. The revised implementation passed all 21 checks. A wider isolated run passed 1222 checks and 13 subtests. This tests scheduling and proof expiry. It cannot establish delivered ranking or user value.
