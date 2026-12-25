## 1. Honor resident drains

- [x] 1.1 Reproduce bypass for both warm-routed and direct HTTP requests with real drain records. Verify the affected requests and queue counts.
- [x] 1.2 Guard ticket creation for the matching node or unit, retain admitted work, and record drain ID with the demand outcome. Test close, timeout, mismatch and unreadable evidence.
- [x] 1.3 Run routing, reader, broker drain and queue regression tests and check the demand ledger fields. Document the operator contract.
- [ ] 1.4 Activate at a safe idle boundary and verify revision and drain evidence on the serving hosts without interrupting requests.

22 December. Before the change both socket controls reported wait_budget_exceeded, even with a real matching broker drain. After the change both rejected a new request with the drain ID and preserved the queued request through completion. The next request ran after cancellation. The 401 routing, drain, queue and lifecycle checks passed on a private Linux worker copy. The two busy hosts shared their respective broker ledger directories and advertised URLs. Their ledgers held 50 records each, below 27 KiB. Activation needs one quiet window on each old process.
