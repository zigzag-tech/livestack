## Context

The fit advisory treated every occupied byte below card capacity as reclaimable unless a hard pin occupied it. Other processes, active work and split layouts break this assumption.

## Goals / Non-Goals

Make a positive fit conditional on evidence. Preserve the distinction between a permanent size failure, pins, temporary pressure and missing data. Keep the host planner authoritative. The fleet snapshot does not establish anti-thrashing deadlines or whether another request wants an equal-priority resident.

## Decisions

Use the lower of simultaneous card readings when reporting fit. Group records on the physical device by unit kind, consistent with host admission. Count a resident once only if its state and single-card footprint make it a plausible victim. Exclude busy, loading, pinned and oversized entries, and omit equal or higher priorities for ordinary requests. An exclusive request needs every resident to leave. Report only the relevant victim prefix and reserve the existing 1 GiB allowance. Distinguish current pressure from a permanently impossible request.

## Risks / Trade-offs

Conservative evidence can miss a conditional preemption. The read-only check can report pressure pending a fresh sample. Never direct a caller to stop live workloads.
