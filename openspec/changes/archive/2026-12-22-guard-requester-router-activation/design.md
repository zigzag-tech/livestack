## Context

On the active requester the only ingress is a single IPv4 loopback listener. The service owns no units, receives requests over HTTP and WebSocket, and issues outbound connections of its own. An upstream connection can remain open after a reader-side timeout. A 300-second upstream wait can outlive a 50-second Hub deadline.

## Decisions

- Require an explicit host and expected prior revision, Linux archive mode without fleetd, one managed systemd user unit, unchanged command and routing settings, a known live PID and matching health contract. Never modify an unrecognized installation.
- Check the listening socket, kernel backlog and all inbound TCP connections including idle HTTP and WebSocket readers on the local port. Count a connected caller even if the process has not accepted it. Read-only outbound sockets to upstream services have no independent clients on a zero-unit router after all inbound connections are gone. This rule is never used for a model server or broker.
- Acquire an exclusive nonblocking lock for the rollout. Extract a pinned repository archive beside the source, compare the running and expected configuration, validate imports, and bound the quiet wait. Recheck ownership and activity at cutover. Timeouts and unreadable evidence stop the update. Keep the old source through verification.
- Limit reusable staging to one activation, bound health checks and use the existing route dry run. Require exact revision and a named target. Preserve diagnostic evidence on a failed activation.

## Alternatives

A pre-upload snapshot is stale by the time the installer acts. Restarting a serving worker as if it were a proxy would break admitted work. An alternate model endpoint would change the routing contract. This mode avoids all three.

## Risk

A new connection can arrive between the last observation and a restart. Keep that interval local and short. A health or dry-run failure is a named failed deployment. Never restart over a new reader to conceal it.
