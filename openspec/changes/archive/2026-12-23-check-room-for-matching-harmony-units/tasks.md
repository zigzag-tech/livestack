## 1. Reproduce

- [x] 1.1 Capture two refused synthetic requests in the route ledger and verify that a single-unit positive control reaches the intended model.
- [x] 1.2 Recreate the filtered candidate and wrong footprint in fleet ranking tests and inspect the ledger reason.

## 2. Correct

- [x] 2.1 Share the request-specific memory decision between ranking and refusal. Test eligibility, warmth, resource bounds and the recorded unit.
- [x] 2.2 Verify related ranking, planner, routing and ledger contracts and validate the specification.

## 3. Release

- [x] 3.1 Verify the router running the corrected logic with a multi-unit trial and confirm the route ledger records the requested unit.

The guarded public requester used the matching-unit fix at 18:49:41 UTC on December 23. In a read-only sample through 19:38:24, 31 of 35 200-token classification routes had a memory exclusion on a multi-unit host. All 31 recorded the matching Qwen unit, zero recorded the unrelated Muse unit, and none refused a target previously serving this request class in the preceding 30 seconds. This is evidence of correct attribution, not proof of spare capacity. Multi-unit integration fixtures independently cover the smaller authorized model fitting in either declaration order.
