## 1. Default reserve

- [ ] 1.1 Reproduce the idle-card discrepancy and one-byte boundaries with the real planner and both read-only interfaces. Assert a dry run reserves nothing.
- [ ] 1.2 Share the default and expose the budget assumption. Update the operator guide. Recheck eviction, pinned work and small declarations without recording a placement.
- [ ] 1.3 Validate the delta and run the relevant placement, broker and planning suites. Confirm there is no admission or ledger write in the advisory.
