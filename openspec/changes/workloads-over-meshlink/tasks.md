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
  - 2026-12-23: xc-tower-ubuntu exposes `harmony-workloads` and `harmony-objects --isolate` (both -> 100.64.0.18:8810, access hosts).
  - 2026-12-23: zz-leaky e2e-1 (canary, 14 jobs clean over ~6 h), then e2e-2 and jingway-1, on livestack-6ccae4cb with
    `meshlink://` authority + object_authority; object_relay kept as fallback (xc-setup 0ddc2e1 mirrors the templates).
  - 2026-12-23: zz-tower0 benchday-cn, unchain-cn and policy-lab-cn workers, same release (its pydantic `_deps` from the
    previous 8923e025 release) and config shape; xc-setup 7c81ea8 records the worker configs.
  - 2026-12-23: xc-mac-studio-apple and -apple-2 (launchd, Xcode Python 3.9) on `livestack-6ccae4cb+py39f11a8ec3`;
    meshlinkd runs as the same user (`local.meshlinkd`). The compilation verifier SDKs stay at 6704afbf: verifier-drift
    differs only in `workloads/windows_proc.py`. xc-setup 0132118 records the configs and plists.
  - 2026-12-23: China submitters (`client.json` on xc-mac-studio, zz-tower2, lappy-bellinzona; the Mac's
    benchday-source-infra config too) use a `meshlinkd` loopback forward, `http://127.0.0.1:18810`, so Node and
    old-checkout Python callers need no change (transport-routes.md). zz-tower0's client.json followed at ~12:55Z,
    after a ~2.5 h network outage there (no reboot); its three workers reconnected over meshlink on their own.
  - 2026-12-23: all eight meshlink workers rolled to livestack-69e2c62e (Mac: `+py39f11a8ec3`), which fixes a retried
    first download refusing the authority's negotiated first block (seen on a meshlink route, hidden by the relay
    fallback). Backups `*.bak-dlfix-20261223`; xc-setup 50b94af records the Mac plists.
  - 2026-12-24: xc-win-1 enrolled (Administrator's `meshlinkd`, S4U task; meshlink 9f06b6e fixes install.ps1
    over SSH). Its three workers (xc-win-1-native as `harmony-worker`, xc-win-1-wsl, xc-win-1-wsl-2 in WSL) use a
    loopback forward `harmony-workloads` on 127.0.0.1:18810 (transport-routes.md); backups `*.bak-meshlink-20261224`.
    Its direct path is off (bind 0.0.0.0:47790 refused; owner not found), so it is relay-only for now.
  - 2026-12-25: xc-win-1's direct path works. Windows had refused binds on TCP 44620-48715 with no visible
    socket and no excludedportrange entry (a hidden reservation, most likely Hyper-V/WinNAT); a reboot cleared it
    and meshlinkd now listens on 0.0.0.0:47790. If the block returns, reboot, or run meshlinkd with
    `--direct-port 41790` (checked free). Do not `net stop winnat` to test it: the stop hangs in STOP_PENDING and
    cuts lima-win's NAT until a reboot (it did, 2026-12-25).
  - 2026-12-25: the edge relay STAYS. Its only enabled door (`nanjing`, `cn-relay.zztech.cc:3389`) carries the
    off-mesh iOS release workflow and the authority's upload grants (benchday `docs/harmony-relay-doors.md`), which
    meshlink cannot reach; Osaka's tunnel is already gone. Meshlink workers keep `object_relay` as the fallback:
    it costs nothing while the door exists (0 fallthroughs on zz-tower0 in the 24 h to 2026-12-25).
    xc-win-1's WSL workers were retired 2026-12-24 and their registrations forgotten (`forget`).
