## 1. Readiness under pressure

- [x] 1.1 Reproduce the mid-round outage on loopback in the fleet probe suite and reconcile the failure with existing route records.
- [x] 1.2 Check bounded reads, membership replacement, failure, expiry and real routing. Verify that only existing evidence updates and no new ledger writes occur.
- [x] 1.2a Exercise multiple renewal intervals with a 74-peer mix and overlapping readers. Preserve all single-read and failure controls in the fleet suite. The demand ledger remains owned by the router.
- [x] 1.2b Bound the first reader’s wait for cached descriptors. Compare HTTP and overlapping views, drain, failures, expiry, uncached reads and registration replacement.
- [x] 1.3 Compare slow rounds against baseline, run routing and observer suites and validate OpenSpec. Assert unchanged route and ledger contracts.

## 2. Rollout

- [ ] 2.1 Verify the staged package and installation guard with the observer ledger left intact.
- [ ] 2.2 Measure post-release discovery, scoped route decisions and chip visibility using the existing route ledger.
