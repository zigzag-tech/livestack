## 1. Guard the full restart

- [x] 1.1 Reproduce a drained broker with a busy dependent in the restart tests. Exercise service ownership, missing evidence and graph bounds without a live mutation. No ledger records before the drain.
- [x] 1.2 Verify the steady idle period and service identity before and after draining. Test late activity and command failure, including cancellation of the exact returned drain.
- [x] 1.3 Verify post-restart health for the broker and dependencies, adapt the operator runbook and pass the restart, drain and planner suites. Validate the specification and check live read-only preflight and the broker's actual drain receipt.

Seven new failure cases reproduced before the fix. The full focused suite passed 343 checks, including refusal to adopt an existing fence. The read-only preflight on zz-joe resolved both speech facades through their actual service PIDs and listener ports. No open broker drain or transfer was present.

An earlier broker-only drain on December 22 propagated a stop to a busy speech service. The broker job was cancelled, its configuration was restored, and the admission fence was released. The dependency exceeded the service manager's 90-second stop timeout. Logs showed repeated refusals, and did not establish the final outcome of the pending request. The service restarted.

Using the corrected guard, the read-only preflight identified the two speech services, then verified their live process and listener identities. After an 18-second quiet interval the broker drained and the guard checked both services again. Drain f1415a6542c5 reached done. The updated broker and both voice services responded, and neither voice service had a second stop timeout.
