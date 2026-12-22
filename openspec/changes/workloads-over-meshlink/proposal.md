## Why

Workload workers and submitters reach the Harmony authority by a Tailscale
address and move objects either over that address or through the edge relay
(`edge_forward.py`, reached by its own public door and kept up by an `ssh -R`
tunnel on the authority host). A cross-region worker therefore depends on two
hand-configured paths: a mesh VPN address and a relay URL list. Path choice
lives in worker config, not in the connectivity layer that exists to make it.

meshlink (the fleet's own connectivity layer) already carries Harmony for jing
and `jingway-worker` (meshlink change `fabric-reach-and-identity`, task 8.2):
the caller names a service, `meshlinkd` resolves it through the roster, picks a
path (direct endpoint or relay door, `mesh-route-core`) and returns a byte
stream. meshlink's design lists "machined, zzops, Livestack workers" as
consumer 4, and folds the Harmony edge relay into its doors "once L0 carries
their traffic". This change makes the workload client that consumer.

Design records this realises: `_plans/route-selection.md` and the
`transfer-routes` change (a mesh route kind delegates path choice to meshlink
and reports one outcome); the `harmony-objects-survive-osaka-outage` proposal
("move the tunnel off SSH; a mesh route kind"). Stale in them: both assumed the
mesh kind would embed `mesh-route-py` and mint its own capability in livestack.
`meshlinkd` now does that on the host, so livestack only speaks its local API.

## What Changes

- A `meshlink://` target for the HTTP dial seam (`transport.py`):
  `meshlink://<svc>@<label>` pins a host, `meshlink://<svc>` lets the roster
  name the one host that exposes `<svc>`. Each connection is one `connect` on
  `meshlinkd`'s owner-only Unix socket; HTTP/1.1 runs over the stream unchanged.
- `WorkloadClient` accepts a `meshlink://` authority, so submitters and workers
  reach the authority over meshlink by config alone.
- A worker's object transfers ride the meshlink route first when the transfer
  authority is `meshlink://`; configured `object_relay` doors stay as fallback
  routes behind it. A new optional worker key `object_authority` names a
  separate service for object bulk, so bulk can use a service exposed with
  `isolate` (its own attachment) and never starve the control stream.
- Failures are named: `meshlink_unavailable` (no daemon / no Unix sockets),
  `meshlink_refused` (the daemon could not open the stream), `meshlink_no_service`
  and `meshlink_ambiguous` (auto-resolution found zero or several hosts).

Not changed: any `http(s)://` configuration (nothing changes until a host's
config opts in); the authority, the edge relay, the authorization model, digest
verification; `mesh://` hostd peers (`mesh_peer.py`).

## Capabilities

### New Capabilities
- `workload-meshlink-reach`: workload clients reach the authority, and move objects, through `meshlinkd`.

### Modified Capabilities
- none.

## Impact

- `node-py/livestack_node/meshlink_dial.py` (new), `transport.py`,
  `workloads/client.py`, `workloads/transfer.py`, `workloads/route_kinds.py`,
  `workloads/worker.py`; `node-py/docs/transport-routes.md`.
- Rollout is per host and needs the owner: the authority host exposes the
  authority as meshlink services, each opted-in worker's config switches its
  `authority` (and `object_authority`) and the worker restarts. Windows workers
  wait for `meshlinkd` on Windows.
