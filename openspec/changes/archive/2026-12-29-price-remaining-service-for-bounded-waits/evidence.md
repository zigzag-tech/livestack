## Queue evidence on 26 December 2026

The HTTP regression produced a 429 before the change. With twenty successful comparable requests, the service estimated sixty seconds of waiting against a two-second allowance. With the change the request waits, acquires after a real release and succeeds. Nineteen samples still produce a 429. An ineligible request still gets a 429. Separate checks force expiry and cancellation while other work holds the slots.

### Chronological replay

Use only timing, service limits, disposition and matching metadata from the selected three-slot unit. Join a single 200-token route with a ten-second budget to a bounded request by hashed request identity, matching HTTP status and timestamps within five seconds. Exclude the first hour and last two minutes of each demand window, cancellations, missing prices, already waiting work and immediate spare capacity. The route records do not prove urgency, so the reconstruction models background priority with promotion after sixty seconds.

| UTC route window | Matched routes | Comparable busy requests | Refusals | Additional refusals that could wait | Mean absolute vacancy error before and after |
|---|---:|---:|---:|---:|---:|
| Dec 25 10:00 to Dec 26 08:58, development | 628 of 630 | 46 | 15 | 6 | 16.82 to 9.85 s |
| Dec 24 22:43 to Dec 25 09:30, separate check | 322 of 326 | 51 | 13 | 6 | 10.28 to 5.26 s |

Only earlier completed responses enter each estimate. Measure error against the second available slot among jobs present at decision time. Separately include later arrivals at their original times to check whether a spare slot actually opened. An initial estimate without the one-eighth margin missed a competing arrival in development. With that margin all twelve additional refusals had an opening within ten seconds, the latest at 9.53 seconds. A full sweep of arrival and completion overlaps reproduced both windows.

Demand timing includes work outside the queue. The reconstruction would have refused two requests that actually ran in the development window. The separate check retained all 38 observed successes. A predicted opening cannot establish that the missing request would have completed, appeared on screen or been selected. Attribute live decisions only with the recorded comparison, status and queue time.

### Isolated verification

The queue, service history, demand, deadline, routing, caller lifetime, drains, ownership, readiness and guarded restart checks passed on the change branch (334 tests). Repeating the available checks on the previous worker pin with only the two serving changes applied passed 265 tests. Each run emitted five warnings. No live requests were generated for these checks.

### Post-release check on December 29

The queue module on the two active dedicated GPU workers matched the merged source byte for byte. The workers reported serving revisions `c0fb5020` and `2ba6c3c0`. In the bounded timing sample, one background generation at 07:00 UTC entered the queue on 43 comparable completions. The original estimate was 54.018 seconds and the revised estimate was 7.405 seconds. The worker refused it after 10.010 seconds at the caller deadline. At 07:15 and 07:17 two classifications with estimates of 11.404 and 13.941 seconds correctly kept the ten-second refusal. The queue made no extra attempt. The timing record proves use and expiry of the guarded calculation. None of these refusals established a display or a useful chip.
