## 1. Default reserve

- [x] 1.1 Reproduce the idle-card discrepancy and one-byte boundaries with the real planner and both read-only interfaces. Assert a dry run reserves nothing.
- [x] 1.2 Share the default and expose the budget assumption. Update the operator guide. Recheck eviction, pinned work and small declarations without recording a placement.
- [x] 1.3 Validate the delta and run the relevant placement, broker and planning suites. Confirm there is no admission or ledger write in the advisory.

Verified on an isolated worker. The old advisory reported an immediate fit for 23,085,449,216 bytes where admission allowed 23,017,974,784. Both public surfaces now agree with the planner. All 344 targeted tests pass, including one-byte differences and a small declaration. Both reads preserve the fleet view. All 22 current specs pass validation, and the changed spec and delta pass strict validation.
