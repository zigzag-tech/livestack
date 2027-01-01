## ADDED Requirements

### Requirement: Warm readiness remains independent of request handling

A warm recipient SHALL perform engine readiness checks outside the request event loop. It SHALL issue at most one readiness read per candidate per warm selection, share concurrent in-progress reads for the same resident on the same loop and discard completed observations. A waiting reader SHALL hold no execution slot and its departure SHALL NOT cancel another reader's check. A positive observation SHALL NOT authorize a load or survive loss of its resident before handoff.

#### Scenario: A slow resident answers several callers

- **WHEN** two warm callers wait on the same engine health endpoint
- **THEN** unrelated requests can still progress, both callers share a single pending health read and their queue admissions and demand receipts stay separate

#### Scenario: A reader disconnects before readiness

- **WHEN** a reader departs during the probe and another still waits
- **THEN** only the remaining reader may take a slot and no engine call is made for the departed reader

#### Scenario: Residency changes during the wait

- **WHEN** a unit is evicted during readiness or before the locked handoff
- **THEN** the warm request receives a stale-route answer without host admission, loading, forwarding or a retained slot
