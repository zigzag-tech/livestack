## 1. Correct the price

- [x] 1.1 Reproduce the lost time through isolated classifier routing. Include mixed and all-cold candidates and inspect the decision and replay.
- [x] 1.2 Account for conflicting tenants, keep normal queue and filter semantics and verify selected and held-back reasons in the placement ledger.
- [x] 1.3 Validate the change, run routing and replay regression tests and compare scoped historical first choices and uncertainty.

## 2. Release and measure

- [ ] 2.1 Merge through review, activate only with the normal router guard and reconcile subsequent scoped route and worker records.

The focused checks reproduced three failures before the fix. All 16 passed after it. The wider run passed 471 tests plus 13 subtests. The change and routing specification passed strict validation. All 23 current specifications passed normal validation. See [the placement replay](evidence.md) for scope and limitations.
