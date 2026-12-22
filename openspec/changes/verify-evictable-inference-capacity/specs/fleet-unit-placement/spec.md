## ADDED Requirements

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
