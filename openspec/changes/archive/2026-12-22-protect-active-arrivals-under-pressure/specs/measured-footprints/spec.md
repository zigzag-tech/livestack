## ADDED Requirements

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
