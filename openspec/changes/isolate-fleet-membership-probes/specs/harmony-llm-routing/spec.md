## ADDED Requirements

### Requirement: Independent fleet readiness observations

For the observe-only fleet broker, unrelated residence probes SHALL progress independently up to a fixed worker limit. Only a successful reading of a current peer SHALL certify its liveness. Overlapping observations SHALL preserve canonical peer and placement order and existing eligibility, age and backoff rules. A host broker that can dispatch actions SHALL retain its serialized snapshot behavior.

#### Scenario: A slow peer cannot hold back a healthy node

- **WHEN** a fleet snapshot has a free worker and a slow peer is awaiting a response
- **THEN** an eligible independent peer can complete and record its own successful reading before the slow request returns
- **AND** the healthy peer receives only one residence request in that snapshot

#### Scenario: A late failure does not refresh a peer

- **WHEN** a probe fails while other observations succeed
- **THEN** it does not certify life and the ordinary membership, degradation and placement rules apply
- **AND** the result contains at most one placement per canonical node and kind as before

### Requirement: Readiness reporting is bounded independently

An observe-only fleet view SHALL issue at most six capability reads simultaneously across its concurrent requesters. Overlapping requests SHALL NOT start a second capability probe for an outstanding peer. They SHALL retain the peer row and never infer readiness from missing, failed or expired observations.

#### Scenario: A descriptor is still outstanding

- **WHEN** a view is waiting for a peer and a second view requests that peer
- **THEN** the second request starts no duplicate probe or recursive wait
- **AND** a different peer can report its successful observation during the same window

#### Scenario: A descriptor fails after its last value expired

- **WHEN** an expired descriptor cannot be refreshed
- **THEN** the peer remains visible with a named failure and the old descriptor cannot certify readiness

#### Scenario: Missing nodes occupy the front of the roster

- **WHEN** descriptors expire together for a full window of missing peers and a peer with current residence proof
- **THEN** the peer with current proof can refresh before the missing peers complete
- **AND** all eligible peers still receive their one descriptor read in that round
