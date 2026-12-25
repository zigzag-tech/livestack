## Context

`meshlinkd` (the meshlink host daemon) offers its operations on an owner-only
Unix socket (`$MESHLINK_HOME/meshlinkd.sock`, default `~/.config/meshlink`). The
wire is one JSON line per connection:

- `{"op":"roster"}` -> one JSON line: the account roster (`hosts[].label`, `hosts[].services[].svc`) or `{"error":…}`.
- `{"op":"connect","target":"<label>","svc":"<svc>"}` -> `ok\n` followed by the
  raw duplex stream to that service, or `err <reason>\n` and close.

`meshlinkd` resolves the target, obtains the access token, chooses the path
(direct endpoint, else a permitted relay door, scored by `mesh-route-core`) and
splices. A service exposed with `--isolate` is served on its own attachment, so
bulk on it cannot delay the heartbeat of the shared attachment.

## Goals / Non-Goals

Goals: workers and submitters reach the authority and move objects over
meshlink by config alone; the Tailscale/edge-relay path keeps working unchanged
and is the fallback; failures are named.

Non-goals: embedding meshlink in livestack (no `mesh-route-py` or token minting
here); changing the authority, the edge relay or meshlink; Windows (no
`meshlinkd` there yet).

## Decisions

1. **A URL scheme, not a route-specific client.** `meshlink://` is handled at
   the existing dial seam (`transport.dial`, `dial_stream`, `KeptConnection`) by
   an `http.client.HTTPConnection` whose `connect()` opens the stream through
   `meshlinkd`. Every caller that takes an authority URL (worker, submitters,
   CLI, `HttpRoute`, `download_into`) gets meshlink with no change of its own,
   and keeps urllib's error surface (`URLError` on dial failure, `HTTPError` on
   status), so retry and failover code is untouched.
2. **`svc@label` mirrors meshlink's own naming** (`<svc>@<label>`). Without a
   label the roster decides: exactly one host must expose the service, otherwise
   the dial fails as `meshlink_no_service` / `meshlink_ambiguous` naming the
   candidates. The resolution is cached 60 s and dropped when a stream to the
   resolved host is refused, so a moved service is found again on the next dial.
3. **Objects: meshlink first, doors behind it.** When the transfer client is
   `meshlink://`, its route is kind `meshlink`, priority 0; configured
   `object_relay` doors move to priority 1 and carry the fall-through
   (`degraded_path: edge_relay_fallthrough`). With an `http(s)` authority the
   route set is exactly as before.
4. **Bulk isolation is a service choice.** `object_authority` (optional) is the
   URL object transfers use; default `authority`. The rollout exposes the
   authority twice: `harmony-workloads` for control and `harmony-objects` with
   `--isolate` for bulk, so a multi-GiB artifact upload never queues behind a
   lease renewal or the tunnel heartbeat.
5. **No new durable state.** The roster cache is per process, in memory, bounded
   by the number of configured services (one or two). Object identity
   (digests) and authorization (bearer token, attempt fence headers) cross the
   stream exactly as they cross HTTP today; `meshlinkd` sees only bytes.

## Risks / Trade-offs

- The worker must run as the user that owns `meshlinkd` (the socket is 0600).
  A worker under a different account fails every dial as `meshlink_unavailable`
  at startup, loudly, not silently.
- One `connect` per HTTP connection: the control client keeps its connection
  alive (one stream), parallel object blocks each open a stream. `meshlinkd`
  multiplexes them on its attachment (or the isolated one).
- The authority host binds the authority on its Tailscale address today; the
  exposed service must point at an address the authority listens on.
