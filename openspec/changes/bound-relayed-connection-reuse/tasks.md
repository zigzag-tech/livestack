## 1. Delayed HTTP connections

- [x] 1.1 Reproduce a delayed second request with a real router pool and worker in `test_llm_relay_idle.py`. Check that each accepted request has exactly one demand row.
- [x] 1.2 Bound listener idle time independently of request and shutdown limits. Verify automatic socket expiry in `test_llm_relay_idle.py` without creating work in the admission ledger.
- [x] 1.3 Run the routing, queue, disconnect and stop tests in isolation. Verify the refusal and request identifiers recorded by the existing route and demand ledgers.
