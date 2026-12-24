## Context

A token ceiling is needed for execution. Treating it as the expected output length can greatly overstate how long a batch slot will remain occupied. For 346 completed requests with a 200-token bound in the early trace, the reconstructed token-bound estimate had 15.9 s mean absolute service error. A cap based on the 90th percentile of previously finished requests, applied only to discrepancies over twofold, reduced that to 8.1 s. The trace contains request timings and resource measurements. No message content, reply labels or user identifiers enter this analysis.

## Goals and non-goals

Improve occupancy estimates without granting a slot early. A change in the estimate can turn an immediate refusal into a bounded wait. Actual release, the existing urgency rule and the caller deadline remain authoritative. No retries, alternate providers, changes to generated text or eviction changes.

## Decisions

The serving process owns a volatile history with at most 64 groups of 96 samples, keyed by configured unit and exact positive output limit through 256 tokens. Its monotonic clock measures elapsed slot occupancy. Prune samples at one hour on lookup and insertion, evict the least recently updated group at capacity, and count only fully consumed local 200 responses. Exclude streams, multi-output requests, unsupported limits and incomplete responses. This avoids applying a distribution of short single answers to long generations. Missing speed still yields the existing queue estimate.

The nearest-rank 90th percentile requires at least 12 completed examples. Apply it only when the measured decode estimate exceeds twice that percentile. Keep the existing elapsed-time overrun rule. No queue depth, active slot count or deadline is adjusted in the estimator. This estimate is shared by the dry run and actual enqueue path.

Serving nodes continue to own the existing bounded demand log. Each local charge carries its source, sample count and uncorrected and applied duration when available. The existing request identifier joins this record to the route record as described by `_plans/decision-ledger.md`. No new identifiers cross the wire. No prompts, identities, alternatives, or response bodies enter the history.

## Risks and verification

A longer answer can outlive a forecast and cause an actual queue deadline. Test that a late response stays charged until release. Compare overestimates, underestimates and observed admission outcomes separately. Keep the price correction local to initially measured short requests, inspect later cohorts independently and use guarded deployment. A rollback to the prior build discards the volatile windows.

## Chronological service replay

Use the local, bounded route and demand logs. Join only a matching request ID, chosen host, successful status, positive elapsed time and measured queue duration for a Qwen4 35B unit. Sort by request arrival. At each arrival reconstruct the measured decode bound from only completed speed samples (last 200, burst median ahead of solo, plus measured first-token overhead). For the candidate, admit only durations of earlier completions of that same unit and limit to the one-hour window. Estimate observed service as elapsed minus queue duration. This includes proxy overhead. Logs from older nodes lack a stream flag and the historical admission estimate, so this is an approximation. It excludes unjoinable traffic. Future measurements use the actual recorded charge.

The split was 05:00 UTC on 24 December 2026. Initial exploration on the 200-token subset used results through approximately 09:03. The stricter twofold, 90th percentile rule below uses the wider capture through 09:16. The later period is chronological validation with reused data. It is not independent confirmation of the policy or evidence of actual chip delivery.

| Later output limit | Joined requests | With 12 observations | Baseline MAE (s) | Revised MAE (s) | Overestimates across 30 s | Underestimates across 30 s |
|---|---:|---:|---:|---:|---:|---:|
| 24 | 140 | 102 | 2.0 | 2.0 | 0 to 0 | 0 to 0 |
| 140 | 344 | 314 | 8.1 | 5.7 | 48 to 23 | 3 to 5 |
| 200 | 336 | 311 | 26.9 | 6.4 | 107 to 13 | 0 to 1 |

At 200 tokens, errors above the ten-second boundary fell from 90 to 83 and errors below it rose from three to five. These are single-slot service errors. There can be other requests ahead, and an additional spare slot is required for background work. No count here implies a would-be admission. The initial 85th percentile experiment at 2,000 tokens increased 30-second underestimates from zero to 15 in the later period. The code retains the long-answer price. No prompt text or human next-action labels were used.

## Verification before deployment

The local proxy initially priced 12 short replies at the full 50 seconds. The integration check now shows the corrected duration on both the local offer and the explanation carried by the next demand record. It verifies the upstream still receives the original 200-token bound, an immediate-only caller is refused while busy, and refused work contributes no observation. The lifetime tests cover a reader disconnect and the timing tests hold a real queue slot past its forecast. On the isolated Linux test host, 446 queue, serving-node, router, ledger and fleet-rank tests passed with no skips. All 22 capability specs and the proposed delta validated.

## One-token classifier occupancy

A one-token classifier still processes a prompt. In a busy window the token estimate was under 0.12 seconds while the request could occupy a slot for many seconds. This lets a queue fill with work that will outlive its budget. Keep a separate group for a single non-streaming one-token chat from the classifier, recognized by the same origin the proxy records. Only this group can raise a charge. A caller marking a normal chat with that origin can influence this estimate, so cap the increase and keep capacity, authentication, priority, dispatch and deadlines independent of that marker.

Use the lower median (nearest-rank p50) after twelve successful observations and cap the candidate at five seconds. Apply it only above twice a finite positive decode estimate. The existing p90 reduction takes precedence. With no measured speed, the queue keeps its usual estimate. A separate group uses the same 64-group budget. A restart discards all observations. Compare the explanation with a live local enqueue under the same origin header. The only additional observation key is a boolean.

### Independent timing check

At 13:35:31 UTC on 24 December 2026 we froze the above lower bound, cap and evaluation criteria ahead of the 13:36–14:36 UTC hour. Require at least 12 comparable one-token prices, observed full occupancy, lower mean absolute errors for both service and next slot, and no increase in false overestimates at 10 or 30 seconds. Use only completions already visible when the charge was made, starting at the last serving restart. The initial report covered the first available node only. At 15:13 we verified an activation on the faster worker at 13:51:31, inside the registered hour. We also read back five arrivals recorded after the initial extraction on the first node. The analysis below supersedes the one-node result. The time window, admission criteria, price rule and comparison thresholds are unchanged.

Use the recorded charge and completion time on each node. Reconstruct the exact pre-change one-token sample count from prior completions, then compute the candidate with its separate classifier group. Require a positive finite measured price with at least 12 preceding samples. A service comparison includes unchanged eligible prices. For remaining time, count each affected running call at each arrival. For next slot, count an arrival once when three priced calls were running, at least one charge changed, and no censored work made the overlap uncertain. Apply the existing overrun rule to both estimates. Do not use a later finish to price an earlier arrival.

- On zz-leaky there were 529 arrivals, including 282 refusals, 12 recorded abandonments and six requests still unfinished at the cutoff. The latter include all five late records. Five successful one-token calls lacked an exact sample-count match. Exclude 16 arrivals with excess apparent occupancy and 42 with uncertain overlap from next-slot scoring.
- On zz-whitby there were 661 arrivals, with 101 refusals and four recorded abandonments. Eight one-token calls were ordinary chat, including two successes. A further 17 successful classifier calls lacked a populated price or enough samples and one lacked a sample-count match. Six of the 149 comparable prices changed.
- The tower contributed no comparable service. The earlier software could label a body interrupted after successful headers as served. A recorded success in this study is evidence of time held, without proof of delivery.

| Worker | Timing prediction | Observations | Original MAE (s) | Proposed MAE (s) | False overestimates at 10 and 30 s, both methods |
| --- | --- | ---: | ---: | ---: | ---: |
| zz-leaky | Classifier duration | 102 | 16.934 | 13.101 | 0 and 0 |
| zz-leaky | Remaining time at arrival | 188 | 26.819 | 26.250 | 11 and 9 |
| zz-leaky | Next free slot | 94 | 10.308 | 9.602 | 3 and 4 |
| zz-whitby | Classifier duration | 149 | 0.643 | 0.625 | 0 and 0 |
| zz-whitby | Remaining time at arrival | 8 | 0.302 | 0.104 | 0 and 0 |
| zz-whitby | Next free slot | 7 | 0.332 | 0.108 | 0 and 0 |
| Pooled | Classifier duration | 251 | 7.263 | 5.695 | 0 and 0 |
| Pooled | Remaining time at arrival | 196 | 25.737 | 25.183 | 11 and 9 |
| Pooled | Next free slot | 101 | 9.616 | 8.944 | 3 and 4 |

These are observational predictions. The sample omits the counterfactual service time of refused calls. It does not establish a reduction in actual refusals or better user outcomes. Check those outcomes after guarded activation and inspect cold starts and independent nodes separately.
