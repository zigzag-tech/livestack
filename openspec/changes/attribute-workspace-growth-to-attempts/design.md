# Disputed disk growth

## Context

The wrapper measures filesystem usage with statvfs. The sampled loop and legacy receipts must continue working. A different job can allocate or free blocks between samples. Even an increase below the cap cannot establish exact attribution.

## Decisions

Label the final wrapper reading explicitly. Only an otherwise clean native exit with complete counters, its own ordinary workspace, no reused environment, and a measured increase reaching the declared disk allowance qualifies for review. Stop owned work before the review in both completion paths. Retain the original measurement as a separate diagnostic when the footprint disproves the breach. Avoid presenting an upper bound as a measured write delta. Keep the historical limit classification code and server-side checks intact.

Use one bounded, descriptor-relative metadata walk of the private attempt directory. Include source, outputs, control data, input objects and hidden entries. Count directory allocation and use the larger of apparent and allocated sizes. Count every link conservatively without traversing symbolic links. Reject mount changes, unstable entries and unreadable data. Limit entries, nesting and elapsed work. This is outside the sampling loop and runs only on disputed receipts. Retain the existing conservative outcome for a footprint at or over the allowance, exhausted budgets, cleanup uncertainty and missing or ambiguous evidence. The procedure measures retained workspace at completion, not peak usage or external writes.

## Risks and rollout

Large workspaces can still receive a conservative charge. Project quotas and physical reserves stay active. A worker rollout requires the standard release procedure. Reverting the worker restores the previous volume-based decision. A successful isolated check does not establish any particular deployed failure rate.
