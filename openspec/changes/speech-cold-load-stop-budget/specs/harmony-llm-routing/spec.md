## ADDED Requirements

### Requirement: Active model warming protects a stopped dictation from post-stop timeout

While an upstream speech node on a dictation session reports fresh `warming` heartbeats, the router SHALL treat that load progress as activity rather than post-stop silence and SHALL NOT expire the session on the no-partial post-stop budget solely because wall time since stop exceeded it. This protection SHALL be bounded by the configured cold admission ceiling from attempt start; after heartbeats stop, any remaining post-stop budget SHALL be measured from the last heartbeat or from stop, whichever is later.

#### Scenario: User stops speaking during a cold load that is still heartbeating

- **WHEN** a client stops capture with no partial received yet and the upstream sends `warming` heartbeats at least every 2.5 s within the cold admission ceiling
- **THEN** the router keeps the same upstream session and stop alive until it serves a final or the cold ceiling is exceeded
- **AND** the router delivers the covered `final` from the same upstream placement instead of refusing with `upstream_final_timeout` after 4 s

#### Scenario: Heartbeats cease without producing a final

- **WHEN** an upstream that sent `warming` stops sending heartbeats and produces no partial
- **THEN** once the no-partial post-stop budget has elapsed since the last heartbeat, the session fails with `upstream_final_timeout` under the existing bounded policy

### Requirement: Slow cold-load warming is not gossiped as target failure

When a dictation session ends in a post-stop final timeout on an upstream that reported `warming` during that attempt, the router SHALL record the unsuccessful outcome in its route ledger and exclude that target for the remainder of the session, but SHALL NOT record a cross-session or peer-gossiped target failure cooldown for the warming event alone.

#### Scenario: Only target is still loading when budget expires

- **WHEN** a session's sole remaining target reported `warming` and a post-stop budget check expires past the cold ceiling or after heartbeats ceased
- **THEN** the route record carries the failure cause for diagnosis
- **AND** `_TARGET_COOLDOWNS`, `_SESSION_FAILURES` and peer `/harmony/speech-cooldown` gossip are not populated by that timeout

#### Scenario: Genuine non-warming stall still cools a target

- **WHEN** a target never reported `warming` on the attempt and fails a post-stop budget or stall check
- **THEN** the existing `report_target_failure` cooldown and gossip behavior applies unchanged

### Requirement: Router warming frames carry measured load estimate when known

Router-originated `warming` frames SHALL include `expectedMs` derived from the chosen node's measured fleet `cold_start_s` telemetry for its ASR unit kind when a positive measured value is available, and SHALL omit `expectedMs` when no such measurement exists.

#### Scenario: Cold target has measured cold-start telemetry

- **WHEN** the router places a session on a target that `_target_cold` reports non-resident and fleet `load.cold_start_s` holds a positive sample for its unit kind
- **THEN** the router-origin `warming` frame sent after `started` includes `expectedMs` in milliseconds matching that measured estimate (bounded to a sane positive range)

#### Scenario: Cold target has no telemetry

- **WHEN** the target is non-resident but fleet view has no `cold_start_s` sample for its kind
- **THEN** the router-origin `warming` frame omits `expectedMs` rather than fabricating one
