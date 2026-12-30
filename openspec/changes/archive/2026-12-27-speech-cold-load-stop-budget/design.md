## Context and principles

The router process (`router.py`) owns per-session loop state (`stop_sent_at`, `last_warming_at`, `last_signal_at`, `attempt_t0`), its process-local cooldown maps (`_TARGET_COOLDOWNS`, `_SESSION_FAILURES`), and the speech route ledger (`ROUTES` via `fr.route_row` / `placement.record_outcome`). Host brokers (`hostd`) own device leases and actual model residency; nodes emit `warming` heartbeats. No durable state is added by this change. Session identity crosses router ↔ node unchanged (`sessionId`, `stopId`, `finalCapturedSeq`); the route ledger key remains the router-minted `request_id`.

Design principles:
1. **A liveness/progress frame is evidence of progress, not silence.** The router already applies this rule to the pre-partial stall (`idle_stall` updates `last_signal_at` on `warming` and caps non-warming silence with `no_partial_cap`, and `warming_active` gates that cap). Post-stop handling must apply the same rule instead of an unconditional wall clock from `stop_sent_at`.
2. **Unhealthy-target memory and slow capacity warm-up are different facts.** `report_target_failure` cools a target for all sockets and peer routers for 45 s. Cooling a target because its cold load outlasted a fixed 4 s post-stop timer actively pushes later requests away from a node that is seconds from serving — especially harmful when it is the only non-leased target. Genuine non-warming stalls still report failure exactly as before.
3. **Estimates come from telemetry or are absent.** `cold_start_s` in the fleet view is measured per unit kind (`load.cold_start_s[kind].value`, `sample_count`). It is a hint (`expectedMs`), never a hard deadline.

## Decisions

### D1. Post-stop deadline anchor and warming guard

In the per-tick loop of `ws_transcribe` compute `warming_active` once (`last_warming_at` set and `now_u - last_warming_at < 2.5`). For a post-stop check with `stop_sent_at is not None` and not `got_final`:
- `stop_budget` stays `SPEECH_STOP_FINAL_TIMEOUT_S` when `got_partial` else `min(SPEECH_STOP_FINAL_TIMEOUT_S, SPEECH_NO_PARTIAL_STOP_TIMEOUT_S)`.
- `stop_since = max(stop_sent_at, last_warming_at)` when `not got_partial and last_warming_at` (otherwise `stop_sent_at`). Non-warming stalls without any `warming` on this attempt behave bit-for-bit identically (`stop_since == stop_sent_at`).
- `warming_load_active = warming_active and not got_partial and (now_u - attempt_t0) <= SPEECH_COLD_ADMISSION_TIMEOUT_S`. When true, skip the `stop_expired` check. Otherwise evaluate `now_u - stop_since > stop_budget`.

Why this bound is complete: while a node heartbeats every ~1 s, the session cannot expire post-stop up to `SPEECH_COLD_ADMISSION_TIMEOUT_S` from `attempt_t0`. After `cold_ceiling` the existing `cold_ceiling` branch (evaluated on the same tick) refuses as `upstream_cold_admission_timeout`. Once heartbeats stop, `warming_active` becomes false after 2.5 s and `stop_since` is the last heartbeat, giving one full `stop_budget` of silence before `upstream_final_timeout`. With partials already flowing, `stop_since == stop_sent_at` and `SPEECH_STOP_FINAL_TIMEOUT_S` applies unchanged.

### D2. Cooldown attribution on post-stop final timeout

In the `stop_expired` branch, call `report_target_failure(target, session_id)` only when `not last_warming_at` (no warming was ever reported by this upstream on this attempt). A target that reported warming but later stalled still fails the session (`refused`/`upstream_final_timeout` or ledger `refused` outcome, `tried` exclusion for this socket, `attempts` ledger entry unchanged), but is not gossiped as a 45 s unhealthy target for merely finishing a slow load. Other failure branches (committed close, `idle_stall`, `no_partial_cap`, `cold_ceiling`) are untouched.

### D3. Router-origin `expectedMs` hint

Add `_target_cold_load_ms(view, target)` beside `_target_cold`: locate the matching node in `view["hosts"]`, inspect its ASR unit kinds (`asr`, `asr_first_speaker`), read `node["load"]["cold_start_s"][kind]["value"]` (seconds) for the first positive finite number with a non-empty `sample_count` (or positive `value` when `sample_count` is absent), and return bounded integer milliseconds (`1000..120000`). Return `None` when unmeasured. `send_warming` passes this into `_warming_frame` for `why_cold` placement hints. `_WS_CLIENT_FIELDS["warming"]` already whitelists `expectedMs`.

## Rejected alternatives

- **Fallback to another engine kind (batch `:8766` `polyasr`) on cold `:8767`:** rejected — `35d997ce` intentionally bound a dictation door to one engine kind (`polyasr_first_speaker` writes only the first speaker).
- **Extending `stop_budget` to a larger fixed constant (e.g. 30 s):** rejected — penalises genuinely wedged engines by making every non-warming stall wait 30 s instead of 4 s. Liveness-gated silence keeps healthy non-warming stalls at 4 s and only warms-bound loads patient.
- **Hardcoding a host list or warm-pinning targets in router config:** rejected — policy must work for any unit kind/capacity mix from live fleet state.

## Testing

Real WebSocket integration tests against the real router app (`node-py/tests/test_harmony_router_stream_guard.py`), asserting client frames, target start counts, cooldown maps, and route ledger causes; unit-level check for `_target_cold_load_ms`.
