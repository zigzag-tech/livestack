## Context

The fleet view contains a vantage broker's leases. Merging another broker's node reports does not turn it into the host's lease authority. A host's own active SQLite store is authoritative through draining, exclusivity and expired draining.

## Goals / Non-Goals

A plan must avoid suggesting the use or eviction of a leased card. A recommendation never reserves capacity. Keep actual admission, priorities, vocabulary and matching unchanged.

## Decisions

Read leases only for the target host. Use the local active snapshot on its owner broker, or the read-only device lease endpoint on an operator-named link. Resolve the name by equality. Never derive destinations from request data, node URLs or merged views. Disable redirects and environment proxies. Bound reads by time, body size, active requests and distinct hosts per batch. Share a read across cards and repeated calls within one batch. Keep network work outside the pure advisory and off the broker event loop's synchronous path.

The host broker owns the only durable state. Exact device IDs cross the authority boundary. Pass only active states keyed by device into scoring. Do not surface owner or request identifiers. A temporary lease takes precedence over reclaim estimates. Keep physical impossibility explicit. Unavailable authority cannot support a positive claim. The caller still needs admission at use time.

## Risks / Trade-offs

A failed or missing link can suppress otherwise viable advice. Name the uncertainty and repair the configured link. Do not treat request timeouts or unrecognized responses as empty lease sets. Reverting the reader restores physical-only advice without changing any ledger or service placement.
