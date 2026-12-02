# Fleet unit placement

## ADDED Requirements

### Requirement: Units are declared once for the fleet

The fleet broker SHALL keep a catalog of units, each identified by a content hash of its identity (model, revision, quantization, engine, engine revision, task attributes) and carrying its needs, a weights content address, an optional footprint prior, host requirements, and economics. Per-host unit files SHALL be generated from the catalog, not written by hand.

#### Scenario: A unit declared once is servable on any qualifying host

- **WHEN** a unit is added to the catalog with host requirements two cards of at least 24 GB
- **THEN** every host meeting those requirements is a placement candidate, without a file on that host naming the unit

### Requirement: Harmony picks the host

For demand no resident unit serves, the fleet broker SHALL rank qualifying hosts by weight-fetch time, measured load time, the host broker's own eviction cost, and distance to the demand, and SHALL send a placement intent to the best host. A host broker MAY refuse an intent its reservation ledger cannot hold within the request's budget; the fleet broker SHALL then try the next host. Every placement decision SHALL be a decision-ledger record naming each candidate's cost.

#### Scenario: A host without room refuses and the next host serves

- **WHEN** the best-ranked host's ledger cannot reserve the unit's footprint within the budget
- **THEN** that host refuses with a reason and the fleet broker sends the intent to the next host, recording both

### Requirement: Weights are fetched on demand

A host broker SHALL fetch a placed unit's weights from the content store into a bounded, content-addressed cache before it reserves cards for the load. A fetch failure SHALL be a refusal with a reason.

#### Scenario: Cached weights cost no fetch

- **WHEN** two hosts qualify and one already holds the weights
- **THEN** that host's fetch cost is zero in the ranking
