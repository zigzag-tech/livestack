## Why

A streaming dictation session placed on a cold speech engine reports `warming` heartbeats roughly once a second while its model loads (measured weight load ~9.2 s, end-to-end cold start ~24-38 s on CUDA nodes; `expectedMs` observed at 8697 ms). The router's post-stop no-partial guard (`SPEECH_NO_PARTIAL_STOP_TIMEOUT_S`, default 4 s) measures wall time from `stop_sent_at` and ignores active `warming` heartbeats. When a user stops speaking during a cold load, the router abandons the session at 4 s and returns 503 `upstream_final_timeout`, even though the worker loads seconds later and transcribes the full buffered utterance. It then calls `report_target_failure`, which puts the loading target into a 45 s local cooldown, marks it busy in `fleet_route`, and gossips the failure cooldown to peer speech routers. Benchday's field log of 2026-12-27 (report `0378c628-554a-47b1-ab7b-1ed391ed3122`, 03:43-03:44 and 04:09 UTC) shows both first and reissued stops killed this way while `warming` frames were arriving every ~1 s.

## What Changes

- Measure the post-stop no-partial budget against upstream load/decode progress rather than raw wall time since stop: while `warming` heartbeats are fresh (`warming_active`) and the attempt remains inside `SPEECH_COLD_ADMISSION_TIMEOUT_S`, a stop does not expire. Once heartbeats cease (or the cold ceiling is reached), the budget runs from `max(stop_sent_at, last_warming_at)` so a target whose heartbeats just stopped is not failed on a stale clock.
- Do not report a cross-socket/cross-router target failure (`report_target_failure` → 45 s cooldown, `fleet_route.mark_busy`, peer gossip) for a target that reported `warming` on this attempt and then hit the post-stop final timeout; true stalls still follow the existing cooldown path. Attempt-local exclusion (`tried`) and route-ledger outcome recording are unchanged.
- Include an `expectedMs` estimate in router-originated `warming` frames from the target's measured `load.cold_start_s` telemetry in the fleet view when available (omitted when unmeasured, never invented).

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `harmony-llm-routing`: dictation sessions that are actively warming up finish loading instead of being cut off 4 s after stop, and active warming is not propagated as target failure to peer routers.

## Impact

`node-py/examples/harmony-llm/router.py` (`ws_transcribe` stall loop, `_warming_frame` helper) and real-socket tests in `node-py/tests/`. No engine kind, placement eligibility, admission lease, protocol field whitelist, or cross-kind fallback change. `_plans/fleet-broker.md` remains the broker/admission design record; what is stale for streaming dictation is the implicit assumption that post-stop silence budgets can ignore a provider's in-progress `warming` load.
