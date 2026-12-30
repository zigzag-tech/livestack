# Bound holds by achievable memory

## Context

Placement can refuse a queue entry after measuring its memory claim against the current host and the worker ceiling. A refusal can leave a hold behind for lower priority work or for work newer than an aged request. An impossible hold is renewed at every round.

## Decisions

Use the same charge computed once by admission for both hold paths. Only measured hosts with a memory claim change. Require the worker's own ceiling and physical memory less the configured reserve to cover that claim. Consider all compatible workers until one on a host can cover it. Use current report data already in the ledger. Preserve static checks on other dimensions and legacy workers.

The admission test still accounts for service peaks, active attempts and memory pressure. These can clear, so they do not reduce the capacity used for the hold eligibility test. Keep equal priority behavior, deadlines, attempt caps and queue ordering. Do not cancel, reroute or reprioritize any existing attempt.

## Risks and validation

The floor and claim can differ in either direction. Use real SQLite queue rounds with both priority and age precedence. Exercise impossible worker and total-memory cases, an exact fit after reserve, transient contention, sibling eligibility, a learned claim and unmeasured capacity. Never use the service summary to assert that a specific job held the capacity. A rollback returns to the previous authority revision through its normal guarded deployment.
