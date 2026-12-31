## Context

A completed cold descriptor states that no unit is resident. It does not authorize a load. The existing ranker can select a cold worker after applying unit requirements, device holds, region, age, load and memory evidence. A pending descriptor can conceal a new exclusive lease and must exclude the worker.

## Decisions

Use the existing renewal window and single scan owner. A measured, fresh worker qualifies for early observation when the completed descriptor identifies a language facade, explicitly reports no unit resident and an empty resident list, names offered units and carries no device hold. Accept only the canonical empty state. Failed readiness checks, foreign listeners, unknown details, unverified registrations and held devices stay out of this class. Keep the current warm path. Never mark a cold worker ready by prediction. The measured residence snapshot and a later descriptor can legitimately differ while an engine loads.

Overlapping views share work. Repeat eligibility requires new reader interest after a successful observation and outstanding original work. At most six simultaneous reads and one outstanding read per peer, with no waits for future deadlines. The same hard expiry and immediate failed-observation semantics apply.

## Ownership and ledger

The observe-only fleet broker keeps volatile timestamps and cached descriptors keyed by current peer URL and registration. It owns no additional durable state. The host broker remains the only residence authority. The public router still owns request and target IDs and the decision ledger from `_plans/decision-ledger.md`. No new caller, worker request or ledger writer is introduced. Compare reasons and choices on identical evidence. A release can restore the previous observer package without a data migration.

## Verification

A real loopback language worker started cold and remained the only match for its request. During a stall on a different facade the first two views routed cold, then the first read past expiry filtered it as capability_pending. The new observer took an early observation, still reported the worker as cold, and the router could select it on fresh evidence. A separate test delayed renewal past hard expiry and verified rejection until completion. It then checked transitions to warm service, a device hold and an explicit failure.

In paired runs with 74 loopback peers, nine were explicitly cold language workers and 39 had positive warm readings. Twelve or 26 other descriptors each took about 4.7 seconds. With the previous observer, cold evidence was unavailable on 54 of 135 and 216 of 297 peer observations. The new version had all 432 readings, with zero simultaneous duplicate calls and a peak of six concurrent reads. Every slow peer was read once. The cold workers received one additional read each in the shorter run and three each in the longer run. The comparison verified the loaded candidate's source digest. An earlier setup mistakenly used the old module in both processes and was discarded.

The isolated fleet, host, mixed transport and routing suites passed 607 tests and 13 subtests. The packaged observer passed a 50-peer startup check and 52 probe checks with the pinned routing boundary. Both builds reproduced all 3,518 placement decisions from the same snapshots. No ledger or routing code was changed. These checks do not establish deployed availability.
