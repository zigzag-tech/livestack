## Context

The local queue measures the duration of short requests. The fleet still forecasts the entire output allowance at solo decode speed plus first token time. They answer different questions. The local quote includes mixed shapes and may use a burst decode bound. From 12:32 through 15:24 UTC on December 28, 277 generation requests reached the requester router. It recorded 243 HTTP successes, 22 refusals and 12 client departures. On 167 comparable completions the faster worker had 4,514 ms mean absolute service error. On 20 at the slower one it had 8,230 ms error. Substituting the local quote everywhere would have increased the slower error to 14,224 ms.

## Goals / Non-Goals

Use observed short durations to reduce repeated overestimation when ranking measured warm peers. Preserve the pure ranker and the route contract. A price cannot turn a cold, stale, unqualified, fenced, leased or busy unit into an available slot. This does not change prompts, queue credits, retry or timeout policy, service limits, classifier pricing, authorization, models or requested regions. A quoted improvement is not evidence that any unchosen worker would have succeeded.

## Decisions

Each serving process owns its existing bounded timing history. Accumulate one distinct group per unit for the proven 200-token bounded text shape, under the existing 64-group bound. Accept only a routed warm chat completion that ran locally, had a valid limit and bounded input, completed with HTTP 200, and reported one through 200 completion tokens. No direct caller, unbounded message, cold admission, refusal, forwarded result, stream, partial delivery or other token limit contributes. Use time occupying the slot, excluding queue wait. Do not retain the body, response, account, request ID or caller label.

Use the nearest-rank 90th percentile of 12 to 96 preceding measurements from one hour. Expire an exported observation at the earlier of its oldest sample reaching one hour and its newest sample reaching 15 minutes. Publish the actual timestamp, count, unit revision and cohort. Only timing metadata crosses the inventory boundary. A restart loses history. Existing node and router ledgers join on their ordinary request IDs. No new durable data is needed.

Use only in an existing finish comparison for a bounded 200-token chat. Require a valid warm observation on the same revision as the positive decode observation. A price replaces first token plus decode only if it is strictly less than half that combined service estimate. Keep estimated queue wait separate. Preserve comparison precision and expose the applied receipt in the ranking explanation, route row and placement replay. Do not promote a cold unit with this observation. Unmeasured work keeps its existing treatment. Filter membership, wait budget semantics and preference policy stay unchanged.

Use the typed request shape instead of classifying prompt words, a private principal or a feature ID. One pre-registered output limit contains all 246 observed successful routed bounded completions with that limit on the two workers in the diagnostic. Generalizing to more limits requires separate evidence. An across-the-board decode adjustment would misprice long completions. Storing caller history in the requester would mix queueing and network delay into the service measurement.

## Risks / Trade-offs

A loaded engine may slow down between snapshots. Successes omit abandoned requests and the observed tail can lag. Never infer a completion or a time saving for an unserved request. Retain all caller and queue limits. Test request and timing validity independently. Activate only on the guarded service path. A reader can be reverted independently because it ignores an unknown measurement.

## Prospective service check

Freeze the rule before 15:45 UTC on December 28. Use arrivals from 15:45 inclusive to 16:45 exclusive with up to one preceding hour of history. Join the requester and local demand rows by opaque request ID. Admit only unambiguous single-attempt, warm, locally completed bounded 200-token calls with known queue and completion count. The diagnostic uses the chip feature and checks coverage of the 200-token group. Require that the preceding completions finished at least 250 ms before the arrival. Use the same 12–96 count, age and conservative half-price test. Include unchanged comparable prices and count all exclusions. Compare absolute errors against observed local service, total minus queue, for calls already priced by the router. Report both worker and combined results. Require at least 30 comparable observations, reduced mean and non-increasing 90th percentile absolute error, with no increase in underestimates over ten seconds before a live change. Keep unavailable forecasts, refusals and cancellations separate. No counterfactual route is scored as a success. If the window is too small, report it as inconclusive and register a new window before examining it.
