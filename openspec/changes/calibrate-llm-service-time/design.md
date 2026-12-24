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
