## 1. Isolate the warm check

- [x] 1.1 Reproduce a blocked loop and duplicate readiness reads with an isolated HTTP engine. Record health and inference counts independently of the demand ledger.
- [x] 1.2 Exercise concurrent callers, cancellation, stale observations and a lost slot handoff. Verify prompt delivery, stale-route receipts and zero extra broker admissions.
- [x] 1.3 Check the routing, queue, disconnect, drain and admission suites and validate OpenSpec. Submit with one demand receipt per attempted caller and keep runtime rollout evidence separate.
