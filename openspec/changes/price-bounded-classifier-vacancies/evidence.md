# Classifier wait evidence

## Live ranking refusals

For the allowed chip-ranking observations from December 28 at 13:45 to December 29 at 07:38 UTC, 27 of 29 normal or interactive calls completed. The other two were single-question, one-token classifications. Both were warm admissions on a three-slot worker and returned HTTP 429 before execution. The first met two earlier waits in the time reconstruction. Its estimate stays unchanged. The second had no competing waiters in the reconstruction. Its first slot was free after 1.19 s, compared with a 77.77 s original prediction and 8.59 s with elapsed service. These are reconstructed waits. A hypothetical grant cannot demonstrate a displayed answer.

## Controls

Two real HTTP routes through the isolated classifier and chat handlers reproduced the 429 refusal for both normal and interactive requests while a supported slot was open to waiting. The corrected request holds a ticket and completes once released. It sends one chat call. A header alone initially let ordinary chat wait 1.50 s. The corrected predicate requires the existing local, single-question receipt. The negative controls include an unissued receipt, a batch, an unrouted call, an unpriced slot, an insufficient cohort and an expired allowance. Withdrawal, priority, real queue expiry, an earlier ticket, missing proof and reserved slots retain their previous behavior. No receipt value enters demand records.

The routing and queue set passed 303 checks. Eight socket checks required the optional server package. Running those with the locked wheel and matching dependencies in an isolated directory passed all 15 disconnect and lifetime checks, including the eight. The latter count overlaps the former.

## Timing replay

All figures use worker timings without prompts, labels, caller identifiers or generated text. At each 15 s grid point inspect the three recorded service intervals and any prior waiting interval. Infer starts from request time and queue delay. Use a successful non-short completion only when it finished more than 50 ms earlier, within the last hour and after the start of the same process. Use the newest 96 at most in the existing price band. Keep the identical 30 s budget and 26.25 s allowance for a revision. Score the next slot release separately from the first opening still available 50 ms later. Each point adds no simulated work to the next point. These nearby points can share jobs and are dependent.

| UTC window | Points | Saturated | Earlier waits | Unpriced | Eligible | Kept grants | Revised |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Dec 28 23:00 to Dec 29 03:00 | 960 | 23 | 10 | 6 | 7 | 6 | 0 |
| Dec 29 03:00 to 07:00 | 960 | 247 | 128 | 10 | 109 | 26 | 83 |

The first window crossed a service restart at 00:03:57 UTC. Retaining jobs across this boundary would give one spurious revision. Clearing the history removes it. This check is incomplete. In development the 83 revisions reduced mean absolute error from 62.023 s to 7.055 s. No revision missed the thirty-second deadline under either opening measure. The last opening was 22.283 s later.

The 08:00 to 12:00 window was discarded as soon as the worker restarted for the device reservation fix at 08:03:09 UTC. Its replacement starts at 08:15 UTC as registered in the design. Keep the comparison on hold for independent evidence.

The replacement from 08:15 through 12:15 UTC used a single process and three slots. All 728 jobs in the observation and its surrounding history had timings. Of 960 grid points, 31 had three occupied slots and 17 of these already had a queue. The rule preserved one grant and all 13 refusals at the remaining 14 points. No decision changed, so this check supplies no estimate of improvement. Keep the change disabled during the final independent observation.

## Independent eight-hour check

The registered December 29 12:30 to 20:30 UTC window used one process with three slots and no restart. The first evaluation stopped at an assertion that still expected 960 samples. Correcting the assertion to match the registered 1,920 points changed neither the grid nor the rules. All 887 jobs in the observation and surrounding history had timings.

Three slots were occupied at 223 points. At 183 of those points the queue already had a waiter. Among the other 40 points the comparison preserved ten grants, kept twenty refusals and revised ten. Mean absolute vacancy error on these ten fell from 53.142 s to 7.135 s. All ten first releases and all ten openings checked again after 50 ms fell within 30 s. The 90th percentile for first release was 13.308 s. The longest time to a usable opening was 21.001 s.

These are simulated arrivals on recorded occupancy. Ten distinct releases across four UTC hours contributed. As a sensitivity check, keeping the first chronological point and then only points sharing no active jobs with those kept yielded eight cases. Their mean absolute error fell from 58.555 s to 8.340 s. The small number of observations gives limited evidence about rare deadline misses. No new user request was made. The comparison meets the prespecified queue criteria in development and the final window. Deployment still needs a safe idle period. This check does not establish the display or selection rate of suggested replies.

## Separate background investigation

Background work needs two slots to stay available. Among 63 scoped ten-second refusals, 61 had one sufficiently close worker match. Fourteen of these had two openings in time with a 50 ms check. One actual rank refusal saw room after 6.631 s. Its later retry did not. The one-slot classifier rule cannot help that request. On the development grid, using the joint service distribution of two or more supported slots with a 75% admission threshold would have admitted 56 additional background waits. Eighteen lacked a usable opening before expiry. No such change is enabled.

## Verification on the proposed revision

The isolated combined run on December 29 passed 756 tests and 13 subtests in 242.64 seconds. It covered the real HTTP and receipt checks, queue history, cancellations, backlog, demand records, router, placement and deadlines. The runner reported 77 warnings. During earlier runs a placement fixture left a planner running, and a socket test sometimes read before its simulated failed send. The combined run includes both test repairs. It used a private network namespace with loopback and no model requests to the fleet.
