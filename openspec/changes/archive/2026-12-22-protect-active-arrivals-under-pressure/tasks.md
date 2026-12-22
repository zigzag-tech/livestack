## 1. Reproduce and fix

- [x] 1.1 Reproduce the two-device admission failure and lease and loading controls in the arrival tests. Check the plan for an unjustified footprint eviction.
- [x] 1.2 Protect active arrivals without granting room on their card. Verify the idle control still emits the footprint event and the other device still receives its grant.
- [x] 1.3 Run planner, broker and ledger regressions, validate the specification and verify the deployed broker through its bounded drain and admission evidence.

December 22, zz-joe. The planner, broker and ledger suite passed 306 checks. Of 26,410 plans in the retained ledger, 6,407 had lost their snapshots to the count bound. The running planner reproduced all 20,003 retained plans with no mismatches and no gaps after the first retained snapshot. A further 22 records were pre-planning refusals under the cancelled broker drain. The new planner preserved 19,310 plans and changed 693 that attempted to evict an active voice unit. In 51 of those, a request could reuse the same resident without a load.

Only the planner changed among 329 deployed modules. Release 5896c833 with 6ab92fb6 applied activated after the linked services were idle. The broker recorded drain f1415a6542c5 as done. Both speech facades answered health checks and the broker resumed admissions.
