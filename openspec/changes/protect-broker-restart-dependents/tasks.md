## 1. Guard the full restart

- [x] 1.1 Reproduce a drained broker with a busy dependent in the restart tests. Exercise service ownership, missing evidence and graph bounds without a live mutation. No ledger records before the drain.
- [x] 1.2 Verify the steady idle period and service identity before and after draining. Test late activity and command failure, including cancellation of the exact returned drain.
- [ ] 1.3 Verify post-restart health for the broker and dependencies, adapt the operator runbook and pass the restart, drain and planner suites. Validate the specification and check live read-only preflight and the broker's actual drain receipt.

Seven new failure cases reproduced before the fix. The full focused suite passed 343 checks, including refusal to adopt an existing fence. The read-only preflight on zz-joe resolved both speech facades through their actual service PIDs and listener ports. No open broker drain or transfer was present.
