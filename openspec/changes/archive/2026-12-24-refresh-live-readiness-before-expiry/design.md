## Context

The observer has a six-read window and one refresh owner. A concurrent view cannot wait for the owner, as a capability response can itself read the fleet. Starting every refresh after expiry creates a gap in the proof during normal I/O.

## Goals / Non-Goals

Preserve a usable window for healthy peers without treating an expired, failed, unobserved or unregistered descriptor as ready. No additional background loop, inferred readiness, alternative target, extra request attempt or change to a placement broker.

## Decisions

At each ordinary fleet read keep the existing refresh owner. Allow a peer with measured residence, fresh membership and an explicit positive capability to refresh once the remaining lifetime is at most one third of its configured TTL, capped at five seconds. Negative and missing descriptors retain the normal due check. Reuse the same acquisition window. Publish a successful read at its actual completion time. Use the unchanged hard due check when returning a view. A failure immediately invalidates a positive observation even during that early window.

## Risks / Trade-offs

This is bounded extra work. At most one read of a healthy peer is eligible per two thirds of a positive TTL. Long stalls, infrequent readers and real failures can still make a peer ineligible. Keep explicit missingness. Compare route outcomes and time without eligible descriptors after activation. Restore the prior observer revision if resource usage or errors regress.
