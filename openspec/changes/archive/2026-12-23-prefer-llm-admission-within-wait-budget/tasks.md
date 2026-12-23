## 1. Evidence and controls

- [x] 1.1 Record measured refusals and reproduce the ordering and receipt faults on isolated workers.
- [x] 1.2 Verify that an explicit allowance and valid queue evidence travel through explanation, first placement and replay.

## 2. Implementation

- [x] 2.1 Prefer an available warm worker to an over-budget queue during measured comparisons only. Preserve every hard filter, unchanged requests and the admission authority.
- [x] 2.2 Keep the attempt status accurate for HTTP 429 and expose the queue and service terms separately.
- [x] 2.3 Run routing, placement, ledger and queue checks, including negative controls and the specification.

## 3. Release

- [x] 3.1 Verify the corrected requester under the activation guard and audit subsequent rates, latency and decisions.

The guarded public requester went live at 18:49:41 UTC on December 23. For one principal and requirement, the 200-token route sample from 13:18 UTC to activation had 294 successes and 186 HTTP 429s. From activation to 19:38:24 it had 25 successes and 10 HTTP 429s. The successful median was 4.731 s with a 27.144 s maximum. All ten refusals were classified as 429 on the attempt. Eight had no reported free slot. These are descriptive, differently sized time windows. They exclude three generation and three vector calls refused with HTTP 503 during the first switch before token metadata was populated. Initial discovery and readiness were subsequently corrected under a separate change.
