# Device reservation readback

## Failure and controls

The router offered a cold worker to an adaptive-chip request while host admission was blocked by an exclusive device reservation. Capability and host capacity disagreed. The isolated integration controls reported eleven failures and one pass before the repair. The related suite passed 189 checks after the repair. These cover clear and active states, invalid responses, timeouts, concurrent reads sharing a single deadline and release.

## Activation on December 29, 2026

[Change 105](https://github.com/zigzag-tech/livestack/pull/105) merged at revision `2ba6c3c0`. Both model workers took the pinned build on the normal guarded, fenced cold path. Earlier busy checks left each active process unchanged. Neither activation took a lease from its holder. The first completed around 06:26 UTC. The second completed around 08:03 UTC.

Eight consecutive paired capability and broker reads on each worker agreed that its device was reserved during an exclusive lease. The fleet view showed both reservations together. In a later read with both leases clear, neither node reported reservation and one was serving the primary model. A further read while both were draining showed both reservations again. The capability cache has a one-second lifetime. A request and a capability snapshot at an exact lease boundary may still race, and host admission remains authoritative.

## Placement observations

In two windows after the first activation, fifteen matched, in-scope chip-generation refusals reached a different warm node. In thirteen of those records the router excluded the reserved device. In two it reported a ready candidate as well. None of the fifteen attempts went to the reserved node. The remaining refusals include busy queues. They are still failures to generate on that attempt.

Before the second activation, three requests around 08:00 UTC went to that cold worker and returned 503 after approximately ten, ten and thirty seconds. Earlier placement records alone cannot establish the exact instant a lease began. Do not attribute these calls to the subsequent restart. A reservation excludes a target, and cannot create replacement capacity. No user content was used for these checks.
