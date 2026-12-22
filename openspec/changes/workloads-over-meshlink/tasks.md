# Tasks

Ledger obligation: none of these is a placement or routing decision of the
inference planners. The object transfer trail (`InputTransfer.last_trail`)
already records which route carried each object; the meshlink route appears in
it by name.

## 1. Dial seam

- [x] 1.1 `meshlink_dial.py`: `meshlink://` parsing, roster resolution with a 60 s cache, `connect` over the `meshlinkd` socket, `MeshlinkConnection`, urllib handler, named `MeshlinkDialError`; `transport.py` routes `meshlink://` through it. Tests: `tests/test_workload_meshlink.py` (a real authority behind a protocol-faithful `meshlinkd` socket), plus `test_live_meshlinkd_stream` against the host's real `meshlinkd` when one runs.

## 2. Workload clients

- [x] 2.1 `WorkloadClient` accepts `meshlink://`; tests: submit, claim, download and upload over meshlink against a real authority (fails before this change: the client refuses the URL).
- [x] 2.2 `InputTransfer` orders the meshlink route first and `object_relay` doors behind it; `route_kinds` registers `meshlink`. Tests: refused stream falls through to a real edge relay; http configs keep their order (`test_workload_edge_forward.py`, `test_workload_routes.py` unchanged and green).
- [x] 2.3 Worker `object_authority` key; tests: worker builds its transfer client from it.

## 3. Docs and rollout

- [x] 3.1 `node-py/docs/transport-routes.md`: the meshlink authority, the two services, the per-host rollout.
- [ ] 3.2 Per-host rollout (owner approval; not part of this change's code): expose the authority services on the authority host, switch opted-in worker configs, restart them.
