# Transport routes

How LiveStack moves object bytes (inputs, artifacts, uploads, downloads, worker to worker)
when more than one path exists. Spec: `openspec/specs/transfer-routes` (change
`transfer-routes`). Code: `node-py/livestack_node/workloads/{routes,route_kinds,transfer}.py`.

## Principles

LiveStack's transport should become more versatile, general and robust over time. It is not
a patch for one consumer; keep application, handler, host and region names out of the core.

1. **Versatile**: a route is a small interface registered under a kind. New ways to move bytes
   (mesh tunnel, object-store bus, LAN peer, http-pull) are new kinds, not edits to old ones.
2. **General**: any object movement uses a `RouteSet`; `InputTransfer` is just the first user.
3. **Robust**: if a route fails, try another; resume, never restart; remember what works
   toward which peer (health is per route per peer, with a circuit breaker).
   Object transfers keep independent read and write health under the peer's
   `/get` and `/put` keys: an authority refusing new bytes with HTTP 507 can
   still serve already-admitted inputs. There are at most two health rows per
   route and authority peer. Successful reads do not reset the write circuit;
   route slots and same-direction circuit limits remain shared and unchanged.
4. **Cost-aware**: routes declare `free | metered | expensive`; policy decides whether an
   expensive route is `never`, a `last_resort` (default) or `allow`ed. Budgets are enforced
   where the bytes pass (the relay) and surface as "unavailable", not as failures.
5. **Resumable**: downloads continue at the saved offset; uploads at the offset the
   authority holds; every chunk and the whole object are digest-verified.
6. **Loud**: each abandoned route is logged with its reason and kept in the transfer's
   trail (`InputTransfer.last_trail`); total failure raises with `route_trail`.
7. **Bounded**: routes per set, trail length, in-flight per route, partial uploads, chunk size.

## Configuring routes

```python
RouteSet.from_config({
  'policy': {'expensive': 'last_resort', 'failure_threshold': 3, 'open_seconds': 5},
  'routes': [
    {'name': 'relay', 'kind': 'edge_relay', 'endpoint': 'https://...', 'cost': 'metered', 'priority': 0},
    {'name': 'authority', 'kind': 'http', 'endpoint': 'https://...', 'cost': 'free', 'priority': 1,
     'constraints': {'directions': ['get', 'put'], 'max_bytes': 2147483648}},
  ]}, client=..., ...)   # context kwargs go to the kind's factory; credentials never live in descriptors
```
Unknown fields are refused. Ordering: not degraded, then `priority`, then cost class, then
measured throughput, then config order.

## Liveness: stall window, ceiling, adaptive blocks

Object downloads (`download.py`, constants in `liveness.py`) are abandoned by liveness, never by a
fixed whole-response clock:

| Rule | Default |
|---|---|
| Stall: no byte for | 20 s (`stall_seconds`; this is the per-read socket timeout) |
| Request ceiling | `max(60 s, nbytes / 64 KiB/s)` (`ceiling_minimum`, `floor_rate`); abandoned as `duration` |
| Object ceiling | `max(max_seconds = 3600 s, size / floor_rate)` |
| Block size | 4 MiB max, 256 KiB min (`max_block`, `min_block`) |
| Next block | EWMA (alpha 0.5) of the last full block's goodput: at or above `slow_rate` (256 KiB/s) double toward max; below it, what the path moves in half a stall window, floored to 64 KiB, clamped; any failed attempt halves |

Per-route overrides go in a descriptor's `options` (the same names). The resume offset is the
bytes already written, so a stall or ceiling costs the bytes in flight, not the object; a failure
still counts against `max_failures`. The trail event carries `block_bytes`, `min_block_bytes`,
`stalls`, `ceilings`, `rate_bps`, and `degraded_path` when a route declared with
`options={'degraded_path': 'mesh_derp'}` carried a transfer after another route was skipped or
failed. `InputTransfer.health()` reports `single_route` for a cross-region worker with fewer than
two non-direct routes (also logged at construction).

The ZZOPS Node client cannot import this module, so the rule is a contract: both sides run
`tests/fixtures/transfer_liveness_vectors.json` (zzops keeps a copy). Change the vectors first.
Parallel fan-out (`parallel` > 1) still uses fixed 4 MiB blocks, with the stall window and
request ceiling applied; a failed block falls back to the adaptive sequential loop.

## Adding a route kind

1. Subclass `routes.Route`; implement `upload(source, digest, size, ctx)` and/or
   `download(digest, out, ctx)`. Raise on failure; return only after bytes are verified.
   Add `unavailable()` if the route can know cheaply that it should not be used (budget, link down).
2. Honour resume: downloads start at `out.tell()` (use `download_into(..., start=)` when the
   endpoint speaks the authority's object API); uploads ask the endpoint where it is.
3. Set `ctx['moved']` to the bytes you moved so health and the trail are truthful.
4. `register_kind('name', factory)`; add a test with a REAL local server that injects resets,
   stalls, 5xx and slowness (see `tests/test_workload_routes.py`).

A mesh kind should delegate its internal path choice to `mesh-route-py` and report a single
outcome to the RouteSet; do not copy the scorer.

## Relay doors are worker config (`object_relay`)

A worker's `object_relay` setting is the list of public doors, in order; moving a door is a config change,
never a code change. Either form is valid (`livestack_node/workloads/doors.py` validates it):

    "object_relay": {"url": "https://door.example/yakgrid-relay", "key": "...", "parallel": 4}      // one door, named `relay`
    "object_relay": [{"name": "ashburn", "url": "https://a.example/yakgrid-relay", "key": "...", "parallel": 4},
                     {"name": "nanjing", "url": "https://b.example:3389/yakgrid-relay", "key": "..."}]  // 1..8 doors

Each door is its own `edge_relay` route (own key, own status check, own budget); a dead door is skipped by name
and the transfer resumes on the next door, then the authority. Names and URLs must be distinct; unknown fields
and URLs with credentials, a query or a fragment are refused. Fewer than two doors on a cross-region worker is
reported as `single_route`. A worker picks the change up on its next restart.

## The authority as a meshlink service (`meshlink://`)

A worker or submitter can reach the authority through the host's `meshlinkd` instead of a mesh-VPN
address (openspec/changes/workloads-over-meshlink). The authority URL names a meshlink service:

    "authority": "meshlink://yakgrid-workloads",          // the roster names the one host exposing it
    "authority": "meshlink://yakgrid-workloads@node-a",   // pinned to host node-a
    "object_authority": "meshlink://yakgrid-objects",     // optional: object bulk on its own service

`livestack_node/meshlink_dial.py` opens one stream per HTTP connection with `{"op":"connect"}` on
`meshlinkd`'s owner-only socket (`$MESHLINK_HOME/meshlinkd.sock`, default `~/.config/meshlink`;
`LIVESTACK_MESHLINK_SOCKET` overrides it) and runs HTTP/1.1 over it, so every caller of the dial seam
gets it unchanged. `meshlinkd` picks the path: the target's direct endpoint when reachable, else a
permitted relay door (`mesh-route-core`). An unpinned service is resolved from the roster (cached 60 s,
dropped when the resolved host refuses); zero or several hosts fail the dial as `meshlink_no_service`
/ `meshlink_ambiguous`. A missing daemon fails as `meshlink_unavailable`, a refused stream as
`meshlink_refused`; both are connection errors (`URLError`), never an empty answer.

Objects: with a `meshlink://` object authority the route set is `meshlink` (priority 0) first, then
any `object_relay` doors (priority 1, `degraded_path: edge_relay_fallthrough`). A failed meshlink
stream resumes on the doors at the offset already moved. With an `http(s)` authority nothing changes.

Bulk isolation is a service choice on the authority host: expose the authority twice, control
without `--isolate`, objects with it, so object bulk has its own attachment and cannot starve the
heartbeat (meshlink `meshlink-reach` spec, "Bulk traffic cannot starve liveness"):

    meshlinkd expose yakgrid-workloads <authority-listen-addr> --access hosts
    meshlinkd expose yakgrid-objects   <authority-listen-addr> --access hosts --isolate

The worker must run as the user that owns `meshlinkd` (the socket is 0600). On Windows the API is a
named pipe that answers only `meshlinkd`'s own account, and the worker service runs as its own account
(`yakgrid-worker`), so a Windows worker uses the loopback forward below instead; so do WSL workers on
the same host, which reach Windows loopback under `networkingMode=mirrored`.

Submitters whose callers do not all speak `meshlink://` (Node `fetch` callers, Python from an older
checkout) reach the same service through a persistent `meshlinkd` loopback forward instead, and keep
a plain `http://` authority:

    meshlinkd forward add yakgrid-workloads <authority-host>/yakgrid-workloads --port 18810
    "authority": "http://127.0.0.1:18810"

`meshlinkd run` picks up `forwards.json` changes without a restart. Path choice stays meshlink's; only
the per-caller dial is replaced by one loopback socket. The forward carries control and object traffic
on the one (non-isolated) service, as the direct address did. Probe: an unauthenticated
`GET /v1/workloads/workers` through the forward answers 401 when the authority is reached.

## In-region package sources (`region` label)

Object transfers ride doors (above); package installs ride the region policy in
`livestack_node/workloads/region_mirrors.py`. A worker labelled `region=<r>` starts its handler
environment from `REGION_POLICIES[r]`, and anything in the worker config's `environment` overrides it,
so no worker needs hand-set mirror variables. `region=cn` sets npm (`registry.npmmirror.com` plus the
better-sqlite3/nodejieba/sharp/electron/playwright binary hosts and `disturl`), PyPI and uv
(`mirrors.aliyun.com`), Hugging Face (`hf-mirror.com`, Xet off), rustup and crates.io sparse
(`rsproxy.cn`), Go (`goproxy.cn`, `sum.golang.google.cn`) and Flutter/pub (`flutter-io.cn`).
Measured from node-h 2026-11-21: registry.npmjs.org and pypi.org timed out at 20 s; the mirrors
answered in 0.3-0.8 s, and `pip download cryptography==48.0.1` took 2.9 s through the mirror.
Registries are verified by their clients (npm integrity, pip hashes, cargo checksums), so a mirror
cannot change a pinned dependency's bytes. Docker's registry mirror is host daemon configuration
(`/etc/docker/daemon.json` `registry-mirrors`), not handler environment.

## Changing a door's key

Every caller of a door holds its one `edge_key`, so replacing it in one step cuts them all off. Instead:

1. In the relay's config set `edge_key` to the new key and `previous_edge_key` to the old one (or a list of up to 4), and restart the relay while no
   transfer is open. All of them work.
2. Move the callers (worker `object_relay.key` and `edge_key`, CI secrets), each restarted while idle.
3. The relay logs `edge previous key still used by <address> token <sha256 prefix of the caller's own token>`, at most once an hour
   per caller. When a full day of normal work logs none, remove `previous_edge_key` and restart the relay.
