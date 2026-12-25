## MODIFIED Requirements

### Requirement: Eviction advice accounts for measured room

The read-only unit planning advisory SHALL recommend eviction only if measured free space on the requested device plus plausible, distinct local victims covers the footprint and the estimated default admission reserve. It SHALL identify its reserve assumption, distinguish a temporary shortage from an impossible footprint and leave the ledger unchanged. A whole-device proposal SHALL require every resident to be eligible to leave.

#### Scenario: Shared memory pressure has no local victim

- **WHEN** a 21.5 GiB unit is proposed on a device with 4.5 GiB free and one idle 1.5 GiB resident
- **THEN** the advisory reports insufficient reclaimable space and does not recommend evicting that resident

#### Scenario: Active work cannot be counted twice

- **WHEN** several peers report the same resident, a busy service or a footprint too large for the device
- **THEN** the advisory credits at most one eligible copy, excludes busy work and never counts a multi-card aggregate as a single-card victim

#### Scenario: An idle unit yields

- **WHEN** a lower-priority resident can free enough space beside a protected service
- **THEN** the advisory names only the yielding resident and leaves the protected service out of eviction warnings

#### Scenario: Proposed unit exceeds the default usable room

- **WHEN** measured free bytes cover the proposal and one GiB of slack but fall short of the default admission budget
- **THEN** the advisory withholds an immediate fit and reports the assumed reserve in bytes

#### Scenario: Tiny proposal on an empty device

- **WHEN** the device has no residents and its available bytes cover exactly twice a declaration smaller than the default reserve
- **THEN** the advisory caps the reserve at the declared size and reports a fit
