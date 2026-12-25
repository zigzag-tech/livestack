# measured-footprints Specification

## Purpose
TBD - created by archiving change harmony-fleet-units-measured-footprints-drain. Update Purpose after archive.

## Requirements

### Requirement: Every load is measured

The process that starts a unit SHALL measure each load: VRAM per card from the driver's per-process accounting, host RAM as the worker cgroup's peak (resident and swap), pinned host memory, and load time from dispatch to resident. Measurements SHALL be keyed by unit identity and placement shape (card count and per-card grant).

#### Scenario: A split load is measured per card

- **WHEN** a unit loads across two cards
- **THEN** the measurement records the primary card and the other card separately, so the next split is planned from what each card held

### Requirement: Measured values replace declared ones

The planner SHALL use a unit's measured footprint for a shape when one exists and the declared prior only before the first measurement. A worker's statement that a grant was too small SHALL be recorded as a measurement of that shape. Measured values SHALL grow on a larger sample and decay only after repeated smaller samples.

#### Scenario: The FLUX declaration is corrected by its first load

- **WHEN** a unit declared at 38 GB is measured holding 43 GB across two cards
- **THEN** every later plan for that shape reserves 43 GB, and the candidate rows name the source `measured`

### Requirement: Disagreement is an event

The reservation ledger SHALL record a discrepancy event when a resident unit holds more or less than its footprint by more than the ledger tolerance.

#### Scenario: A unit outgrows its footprint

- **WHEN** a resident unit's measured hold exceeds its footprint by 2 GB
- **THEN** a discrepancy event names the unit, the card and the difference, and the next measurement raises the footprint

### Requirement: Pressure relief respects active arrivals

When measured device pressure is attributable to a recent arrival, the pressure pass SHALL leave the arrival resident and fully charged while it is busy, leased or loading. It SHALL NOT select an older resident instead. A shortage on one card SHALL NOT by itself prevent a valid independent grant on another card. The broker SHALL continue recording only actual planned actions in its existing ledger.

#### Scenario: Busy arrival on a different card

- **WHEN** a recent resident overran its footprint and is serving a request, and another request fits a different idle device
- **THEN** the pressure pass emits no eviction for the busy resident or its neighbour
- **AND** the independent load and grant proceed through normal admission

#### Scenario: No fictitious capacity

- **WHEN** an active arrival is the only reclaimable capacity for a lower-priority request on its own card
- **THEN** the planner leaves the bytes charged and defers that request

#### Scenario: Arrival becomes idle

- **WHEN** the next snapshot still shows a shortage and the recent arrival is idle, unleased, fully loaded and beyond its minimum residence
- **THEN** the pressure pass can again shed that arrival and record the footprint discrepancy
