## 1. Reproduce and fix

- [x] 1.1 Reproduce the two-device admission failure and lease and loading controls in the arrival tests. Check the plan for an unjustified footprint eviction.
- [x] 1.2 Protect active arrivals without granting room on their card. Verify the idle control still emits the footprint event and the other device still receives its grant.
- [ ] 1.3 Run planner, broker and ledger regressions, validate the specification and verify the deployed broker through its bounded drain and admission evidence.
