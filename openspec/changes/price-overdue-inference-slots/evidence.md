# Occupied slots and queue deadlines

On 2026-12-22 three consecutive short generation requests selected the longer-context worker and each received a queue deadline refusal after 30 seconds. In two cases the router priced 200 tokens at 11 seconds and allowed zero seconds for the wait. Another resident worker was priced at 21.6 to 24.2 seconds. A separate read of the long worker showed two occupied slots, two queued requests and a zero interactive wait. This evidence establishes an incorrect estimate. It cannot establish when the other worker would have finished.

## Chronological service probes

At 13:03 UTC the last 16 MiB of each host's bounded demand log were read locally, limited to the preceding 24 hours. No content, identities or requests were copied. Use only completed 200 and 499 records with both measured queue and elapsed time. Approximate each service interval as request start plus queue time until request start plus elapsed time. Group by host and unit. For each start update a 0.2 EWMA from intervals that had already ended. Skip the first 20 starts. Probe overdue service at this estimate and every 15 seconds thereafter for up to ten points per job, stopping on release.

The table compares zero residual with half the elapsed time capped at 60 seconds. It describes the last 30% of starts in time order. A missed wait means more than 30 seconds remained when the estimate was at most 30. An overestimate means the opposite.

| Unit and host | Intervals | Overdue probes | Mean absolute error in seconds | Missed waits | Overestimates |
| --- | ---: | ---: | --- | --- | --- |
| 35B, tower | 11014 | 1274 | 18.6 → 15.5 | 187 → 128 | 0 → 27 |
| 35B, leaky | 3661 | 838 | 58.4 → 44.8 | 408 → 176 | 0 → 71 |
| 35B long, leaky | 2640 | 447 | 70.4 → 60.7 | 155 → 82 | 0 → 30 |

These are development measurements used to choose the estimate. Long requests contribute multiple correlated probes. Service includes transport and disconnects. The EWMA is a proxy for an initial estimate. The fleet also uses measured decode speed where available. These are per-slot errors and cannot be counted as admission improvements or user actions. An estimate can reject useful work too early. The real queue deadline and its explicit refusal are unchanged. The HTTP integration test reproduces the selection error against competing worker offers and checks release.
