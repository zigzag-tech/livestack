## Context

The broker dispatches evictions before loads. One unsafe pressure eviction can prevent independent placements across the entire host. The rejecting node protects its in-flight work correctly.

## Goals / Non-Goals

Make the measured-pressure pass respect active work. Preserve the shortage and retain responsibility on the recently arrived unit. Keep normal demand-driven preemption and all leases intact. The change does not alter how the broker reacts to a real dispatch failure.

## Decisions

Check the activity of the actual newest resident after it was identified. Excluding active units from arrival detection would incorrectly select an older neighbour. Stop pressure relief for that device when the arrival is active. Never count its memory as released. A later snapshot with an idle arrival beyond its floor follows the normal oversize eviction path. The explicit busy-preemption option belongs to priority decisions, not an unsolicited oversize eviction.

Host brokers own leases, reservations and the existing decision ledger. A placement crosses the planner boundary as a unit kind, device id and activity flags. The planner owns no durable state. Existing dispatch and ledger emission continue to record real grants, deferrals and evictions. A protected oversize resident causes no fictional eviction or reservation release.

## Risks / Trade-offs

A busy tenant can keep its card over budget for longer. That device remains fully charged. Fresh measurements, normal admission checks and later reconciliation continue to apply. An unrelated workload must satisfy its own device, footprint, placement and host-memory constraints.
