# Measure the first vacancy

## Context and goals

The controller already records up to 96 successful local non-short completions per price band for an hour. It excludes failures, disconnected work and other units. The current background calculation needs two free slots. A normal or interactive request can use one. Its deadline and the queue's current capacity remain authoritative.

## Decisions

Limit the new case to a routed one-question classifier with a pending, locally issued slot receipt and an internal single-label price, an explicit one-token limit and a remaining allowance above zero and at most 30 seconds. Evaluate it only if the baseline estimate exceeds the allowance. Retain the existing exclusions for a single slot, a reserved subpool, a waiting ticket, incomplete active prices or a full queue. Use exactly the existing per-slot estimate, including the minimum of 20 surviving observations, nearest-rank 75th percentile and twofold overestimate requirement. Use the earliest prospective vacancy and require it to fit within seven eighths of the allowance.

Keep the background comparison and its existing record unchanged. Write a distinct numeric comparison to the same bounded demand record on evaluated classifier requests. No new state survives the operation. Accepted work joins the existing queue, where a later higher-priority ticket can still win. Cancellation and expiry must relinquish the place and preserve the current HTTP status and deadline. No warm prediction, router choice or public queue quote changes.

## Verification

Reconstruct the two 30-second refusals and accepted controls using only authorized timing observations. Verify both the vacancy and the presence of prior waiters. For independent checks, use anonymous worker timing only. Place one hypothetical normal classifier with a 30-second queue allowance every 15 seconds at fixed UTC boundaries. Development covers December 29 03:00–07:00 UTC and an independent earlier check covers December 28 23:00–December 29 03:00 UTC. Admit only observed three-slot saturation, no reconstructed queue and positive prices. Score earlier completed work only. Separate first vacancy errors from actual competition, missingness, refusals and deadline risk. No simultaneous synthetic jobs, additional model traffic or user labels. A useful result must reduce absolute vacancy error on revised cases in each window, preserve all initial grants and show no deadline miss on more than 5% of newly allowed waits. If a window is empty report insufficient evidence.

The earlier window contained only one revised observation. Before 08:00 UTC on December 29, add an independent 08:00–12:00 UTC check with the identical 15-second grid and rules. Keep the model, 30-second limit, margin and first two windows unchanged. Treat an incomplete window, restart or change in slot count as incomplete evidence.

At 08:02 UTC the previous device lease reporting fix passed the standard restart guard while this worker was stopped under an exclusive reservation. That breaks the original 08:00–12:00 UTC window. At 08:03 UTC register December 29 08:15–12:15 UTC as the replacement check with identical rules. Discard the interrupted window in full. If the replacement also has a break, use the next full four hours starting on the first 15-minute UTC boundary after that break. Report each break separately. Do not change the timing grid, evidence thresholds or eligible classes.

At 12:26 UTC, before examining the following interval, register one further independent observation on December 29 from 12:30 through 20:30 UTC. Allow seven minutes for completion records and evaluate only after 20:37 UTC. Use 1,920 points, the same 15-second grid, worker process, three slots, thresholds and comparison rules. Keep all intervals separate. Require improvement on revised cases, preservation of initial grants and both deadline checks to pass in development and this independent observation. Report prior inconclusive checks alongside them. Missing observations, a process or capacity change, or zero revised cases leave this observation inconclusive. Do not pool intervals or extend the window again. Leave the change disabled if evidence is insufficient.

## Risks and rollout

Intervals derived from HTTP timing include some proxy overhead. Starts separated by less than the timing error may be ambiguous. Exercise the real HTTP path and direct queue invariants. Deploy only on an idle measured worker using a pinned release and the normal restart guard. Monitor observed grants, completions, expiry and downstream reply outcomes separately. Roll back through guarded pin restoration on regressions.
