# Keep overdue service visible until release

## Observed behavior

A live two-slot worker reported two in flight, two waiting and an interactive wait of zero. Three 200-token requests each lost 30 seconds before the serving worker refused them. The timer incorrectly implied that a slot was already usable even as the same engine continued long work. A new arrival cannot overtake running work.

## Decision

Keep an unchanged prediction up to its expected end. At or beyond the estimate, the residual for a still-active slot is half its elapsed time, at least one millisecond and at most 60 seconds. Recent service times favor a proportional estimate over a constant or an unbounded penalty. A slot is free on release. A spare slot still costs zero. Only currently active work gets a residual. Continue simulating pending tickets from their predicted starts, including reserved background capacity and priority. Use the same estimate when pricing sends observed by the router after a sample with spare capacity. Do not mutate the shared fleet snapshot.

The queues and outstanding send records already own their local clocks and release events. The active queue uses monotonic time. The router uses its existing sample comparison clock. Retain no new history. The route ledger and demand ledger continue to own their own bounded records, linked by the existing request identifier. No new identifier, raw content or account information crosses a process boundary. The existing estimate fields carry the price.

## Evaluation and risks

Use a chronological service-time probe from the local bounded ledgers, with no prompts, labels, identities or traffic replayed. Keep every unit separate. A busy lane can finish early and a long one can continue past another estimate. Compare overestimates as well as late calls. The admission estimate can proactively decline a request that might finish sooner, so preserve the actual deadline and never turn a refusal into an automatic retry. Roll back through the guarded fleet rollout if warm routing regresses.
