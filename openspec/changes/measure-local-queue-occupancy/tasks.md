## 1. Admission evidence

- [x] 1.1 Demonstrate hidden route delay and missing decision evidence. Verify the existing demand log against the real queue before changing it.
- [x] 1.2 Capture local acquisition and release under the queue condition. Test immediate grants, queued starts, idempotent release, refusal, expiry and cancellation in recorded receipts.
- [x] 1.3 Exercise real HTTP and persisted demand rows, including previous wait, revised price, missing observations and disconnect. Run queue, demand, routing and OpenSpec checks. Preserve headers and log bounds.

## 2. Delivery

- [ ] 2.1 Submit the tested revision. Confirm guarded adoption and check release intervals, counts and outcomes on the demand ledger. Record coverage before using any new wait estimate.

## Checks on December 29

In a three-slot worker observation, 568 of the five-second samples appeared to exceed capacity when using request elapsed time less queue time. Of 934 grants with an in-flight observation, 153 included a measured routing hold. Removing the recorded routing hold reduced the excess to 61 samples. Even the corrected series cannot establish the exact occupancy or show how many refused users would have started. Do not use it to override admission.

The initial HTTP test failed on missing local queue evidence. After the change, the real HTTP and persisted demand checks verified refusal and revised estimates, immediate and queued slots. Disconnect, grant races, deadline expiry, predecessor order, timing after broker work and unchanged billing checks passed. The focused suite passed 75 tests. With the compiled planner at the same revision and the declared WebSocket dependency installed, all 527 related tests passed together without a skip. The delta and demand spec passed strict validation. All 23 current specs passed regular validation. Five unchanged specs produced strict failures before archive.
