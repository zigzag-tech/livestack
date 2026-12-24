## 1. Isolate admission

- [x] 1.1 Reproduce the starvation case and bound eligible requests by actual payload and cap.
- [x] 1.2 Enforce both ceilings and reuse the queue's existing priorities, deadlines and cancellation.
- [x] 1.3 Quote request-specific capacity and validate worker declarations.
- [x] 1.4 Exercise both routing and admission with real queue contention and the broader test suite.

## 2. Verify delivery

- [x] 2.1 Evaluate the same model under mixed synthetic load at a guarded idle window and record the rollout decision.

## Verification 2026-12-24 UTC

A three-slot saturated engine refused the bounded background request. Under the proposed five-slot ceiling and two-slot reservation, three long calls still occupied three slots. An additional long interactive request was refused while a bounded background call and bounded interactive call both started and all slots were returned. The exact private trial configuration was loaded into an isolated worker and the generated engine command retained five slots and the shared 131072-token context. A separate request with a 257-token bound was excluded. A stale offer with a waiting long call and an inconsistent parallel override both have regression coverage. The isolated Python suite passed 564 tests and 13 subtests.

A timing-only re-enactment on observed arrivals from 14:46:48 to 15:44:59 UTC used the real queue. There were 56 chip refusals and one disconnect. We supplied successful job durations only at release, used per-group medians from earlier completions for unobserved durations, assumed normal 30-second waits for other work and background 10-second waits for chips, and excluded the other 27 disconnects. Including all 830 other calls and treating every explicit short cap as eligible gave 9, 28 and 40 chip starts out of 57 at three slots, five shared slots and five including two protected slots. The other start counts were 412, 614 and 631 respectively. Doubling service times at five with protected capacity reduced these to 19 and 467. Eligibility and durations of refusals are unknown. These are simulations of starts, not observed replies, usefulness or capacity proof.

## Private mixed-load trial, December 24 UTC

The five-slot Q5 worker served 51 of 51 synthetic calls, each with the requested model, a normal stop and a checked answer. The initial controls tested warm-up, a concrete next action and a deliberate empty result. Six paired comparisons followed. Each pair ran three concurrent ordinary requests with and without an additional bounded background request and an additional bounded interactive request. Pair order alternated. All six mixed groups reached five concurrent requests with no queued requests observed. All twelve short responses passed the target and shape checks in 2.156 to 6.705 seconds.

| Pair | Ordinary tokens each | Ordinary maximum alone, ms | Ordinary maximum with two short requests, ms | Background, ms | Interactive, ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1 | 105 | 8454 | 12211 | 6705 | 6434 |
| 2 | 105 | 5656 | 10732 | 2704 | 2195 |
| 3 | 105 | 10201 | 7878 | 2589 | 2156 |
| 4 | 105 | 5799 | 11613 | 3768 | 3259 |
| 5 | 240 | 20680 | 22274 | 5905 | 5395 |
| 6 | 240 | 20936 | 22560 | 6016 | 5406 |

The sum of ordinary maxima increased from 71.726 to 87.268 seconds (+21.7%). The first four pairs varied widely with repeated prefixes. The final two pairs used different batch tags and longer outputs. They added 7.7% and 7.8% to the slowest ordinary request. The shared 131072-token pool and five actual slots were verified, with no maximum-length load exercise. The transient service recorded a 12326 MiB memory peak and no memory limit, swap or OOM events. Measurements at request boundaries left at least 21467 MiB of GPU memory free. Memory cached before service start can be charged elsewhere. These are sampled costs on a CPU-offloaded worker. Other tenants remained idle in the trial. Their performance under contention is unknown.

## Separate Q4 load tests

On a second device, the private 19 GiB service ran only one warm-up per loading mode. Both returned the expected text and an HTTP 200. Both stopped at the unchanged 0.5% host memory pressure threshold. The services used no swap and the cgroup recorded no limit or OOM events. The first worker had substantial major faults. An independent workload also contributed to pressure outside that run.

The memory-mapped warm-up took 35.552 seconds. The second warm-up took 18.513 seconds with direct I/O verified on both model shards. Its observed 10-second host memory pressure average reached 19.67%. Its memory counters included shared memory. Treat each as one interrupted experiment. Neither configuration qualified for mixed load. Both services were removed and all private trial resources released. No production setting changed on this device.

## Rollout decision

Keep this feature opt-in. Leave the single observed Q5 worker on two reserved slots with the ordinary ceiling unchanged at three. Do not extend the setting to other hardware. More available slots do not bound engine time.

For the one-hour windows on either side of activation at 21:05:47 UTC, group worker records by completion. The 200-token cap is a workload indicator. It does not uniquely identify chip generation or a user. Before activation 2 of 22 such requests succeeded and 20 were refused. Afterwards both requests succeeded, in 4.015 and 14.637 seconds, with no recorded queue wait. One overlapped three other requests. Uncapped requests decreased from 200 to 10. The successful uncapped calls also changed from a median of 147 generated tokens to 731.

One classifier request and one uncapped request ended in HTTP 499 during an overlap of four. Both had entered inference. Traffic volume, worker availability, routing and request sizes changed. These observations establish that the new capacity was used. They cannot establish an improvement in overall latency, success rate or useful recommendations. Re-evaluate if ordinary work slows or caller cancellations persist.
