## ADDED Requirements

### Requirement: Live readiness can renew during a slow fleet read

While an observe-only broker is still gathering other descriptors, the refresh owner SHALL make progress on an independent measured, fresh, positive peer that enters its normal renewal window. The owner SHALL keep capability reads bounded by six, preserve the existing validity window and registration check and prevent overlapping readers from duplicating or waiting on a pending read. A view SHALL NOT wait solely for a future renewal. A failed renewal SHALL immediately supersede any earlier success.

#### Scenario: The last healthy descriptor enters its renewal window
- **WHEN** unrelated missing peers are still being probed and a healthy embedding peer becomes due
- **THEN** its current reading can be renewed before the slow probes finish
- **AND** an overlapping reader can select it using that new reading

#### Scenario: Renewal fails or meets a replacement
- **WHEN** a pending renewal fails or its registration is replaced
- **THEN** the failure or missing evidence cannot be treated as a ready descriptor
- **AND** the replaced observation cannot certify the new registration

#### Scenario: More than one deadline passes
- **WHEN** other original reads remain outstanding through another renewal interval and overlapping clients request new views
- **THEN** the same owner can renew a positive observation at its next real deadline without starting a duplicate
- **AND** no renewal extends the lifetime of a failed observation or delays remaining peers indefinitely

#### Scenario: A slow round outlives its first reader
- **WHEN** an observe-only view with caching enabled spends four seconds reading capabilities
- **THEN** the first reader can return completed, unexpired results with named pending rows for unverified nodes
- **AND** remaining observations finish under the same single owner and six-read limit
- **AND** newly arriving readers can see completed progress without another probe of outstanding peers
- **AND** a failure of the owner is surfaced

#### Scenario: The observer has nothing left to do
- **WHEN** all pending observations are complete and no renewal is due
- **THEN** the request returns without waiting for another eligibility deadline
- **AND** a host broker that dispatches work follows its existing schedule
