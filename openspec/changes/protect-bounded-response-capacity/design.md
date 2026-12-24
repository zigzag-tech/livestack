## Context

A single available warm model carries both open-ended calls and short text decisions. Three long generations can occupy all three slots longer than the entire wait allowance of an interactive decision. Background calls also need room for a later interactive call. Counting only previously completed work at the 57 chip arrivals found 47 with no other queued or active request known to have an explicit short limit. That retrospective count omits incomplete work and lacks prompt shapes. It is diagnostic, not a forecast or an estimate of delivered value.

## Goals / Non-Goals

Allow additional engine slots to serve bounded text without permitting more concurrent long work. Preserve one queue per unit, the engine maximum, urgency, total waiting cap, wait allowances, and unaltered model requirements. Never interrupt an existing generation. Leave all existing worker sizes and policy settings unchanged.

## Decisions

A top-level unit setting protects a count of physical slots. Validate it against the engine concurrency at load. Count all active work against the engine ceiling. Also count unbounded work against the engine ceiling minus the reserve. Unaged background work must leave one slot available in every population it occupies. Short work may use the whole engine. No worker or caller is identified by name.

Admit a short request only for a single, non-streaming, explicitly output-limited chat with simple text messages and bounded input. Ambiguous shapes consume ordinary capacity. Compute this property from the request on the worker. Never trust an assertion by a client. A router applies the same predicate for estimates. Non-chat paths cannot claim reserved room.

Preserve priority and FIFO among waiters that can use the available capacity. A blocked general request may not hold an otherwise unusable reserved seat. Model occupied intervals and previously admitted waiters with the same two ceilings. Keep the actual active count for draining and observation. Quote both classes without mutating the fleet snapshot.

## Risks / Trade-offs

Shared memory, prefill or decode costs can dominate even when more slots are available. Use opt-in only. A private trial must demonstrate bounded responses, real occupancy, unaffected longer work, context capacity and adequate resources for co-resident services before any rollout. Remove the setting and restore the prior worker size at a guarded idle window to revert. No capacity claim follows from queue tests.

## Validation

Run concurrent and asynchronous requests through the real queue. Cover the saturated long workload, the last interactive slot, cancellation, promotion, stale offers, contention, invalid shapes, unconfigured units and ordinary traffic. Verify the route using synthetic bodies only and compare non-content timing summaries before and after any activation.
