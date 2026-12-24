## ADDED Requirements

### Requirement: Cold observer publication requires an inventory

For an observe-only broker with registered or seeded peers, the first successful HTTP fleet response SHALL follow a completed residence snapshot in that process. The first reader MAY perform one such snapshot under the normal observation lock. A reader overlapping an incomplete first observation SHALL NOT wait on the owner or start another snapshot. It SHALL return a named temporary failure. This rule SHALL NOT cause additional observations on dispatching hosts, empty rosters or subsequent reads.

#### Scenario: A reader precedes the first reconcile

- **WHEN** a healthy peer provides its model attributes only through residence and the first read arrives before the periodic reconcile
- **THEN** the view includes its measured unit with normal membership and descriptor checks
- **AND** later reads use the ordinary observer state

#### Scenario: A cold peer is still being measured

- **WHEN** a second reader arrives before the initial observation completes
- **THEN** it gets HTTP 503 with a named pending condition and no further probe
- **AND** once the owner finishes a normal read can succeed

#### Scenario: A peer is not reporting

- **WHEN** a completed snapshot finds no usable units
- **THEN** the observer preserves the ordinary membership and failure information
- **AND** it does not probe again on every fleet read
