# fleet-unit-placement Specification

## Purpose
Define how the fleet describes a unit, estimates whether it fits and selects a host. Each host checks its own resources and grants any placement.

## Requirements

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

### Requirement: Eviction advice accounts for measured room

The read-only unit planning advisory SHALL recommend eviction only if measured free space on the requested device plus plausible, distinct local victims covers the footprint and its margin. It SHALL distinguish a temporary shortage from an impossible footprint. A whole-device proposal SHALL require every resident to be eligible to leave.

#### Scenario: Shared memory pressure has no local victim

- **WHEN** a 21.5 GiB unit is proposed on a device with 4.5 GiB free and one idle 1.5 GiB resident
- **THEN** the advisory reports insufficient reclaimable space and does not recommend evicting that resident

#### Scenario: Active work cannot be counted twice

- **WHEN** several peers report the same resident, a busy service or a footprint too large for the device
- **THEN** the advisory credits at most one eligible copy, excludes busy work and never counts a multi-card aggregate as a single-card victim

#### Scenario: An idle unit yields

- **WHEN** a lower-priority resident can free enough space beside a protected service
- **THEN** the advisory names only the yielding resident and leaves the protected service out of eviction warnings
