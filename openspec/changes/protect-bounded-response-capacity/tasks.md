## 1. Isolate admission

- [x] 1.1 Reproduce the starvation case and bound eligible requests by actual payload and cap.
- [x] 1.2 Enforce both ceilings and reuse the queue's existing priorities, deadlines and cancellation.
- [x] 1.3 Quote request-specific capacity and validate worker declarations.
- [x] 1.4 Exercise both routing and admission with real queue contention and the broader test suite.

## 2. Verify delivery

- [ ] 2.1 Evaluate the same model under mixed synthetic load at a guarded idle window and record the rollout decision.

## Verification 2026-12-24 UTC

A three-slot saturated engine refused the bounded background request. Under the proposed five-slot ceiling and two-slot reservation, three long calls still occupied three slots. An additional long interactive request was refused while a bounded background call and bounded interactive call both started and all slots were returned. The exact private trial configuration was loaded into an isolated worker and the generated engine command retained five slots and the shared 131072-token context. A separate request with a 257-token bound was excluded. A stale offer with a waiting long call and an inconsistent parallel override both have regression coverage. The isolated Python suite passed 564 tests and 13 subtests.

A timing-only re-enactment on observed arrivals from 14:46:48 to 15:44:59 UTC used the real queue. There were 56 chip refusals and one disconnect. We supplied successful job durations only at release, used per-group medians from earlier completions for unobserved durations, assumed normal 30-second waits for other work and background 10-second waits for chips, and excluded the other 27 disconnects. Including all 830 other calls and treating every explicit short cap as eligible gave 9, 28 and 40 chip starts out of 57 at three slots, five shared slots and five including two protected slots. The other start counts were 412, 614 and 631 respectively. Doubling service times at five with protected capacity reduced these to 19 and 467. Eligibility and durations of refusals are unknown. These are simulations of starts, not observed replies, usefulness or capacity proof.

This implementation is opt-in. Keep the private trial and hardware acceptance work open.
