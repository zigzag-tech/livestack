# fleet-supervision-ownership Specification

## Purpose
TBD - created by archiving change move-fleetd-to-zzops-supervision. Update Purpose after archive.

## Requirements

### Requirement: Single supervision owner
Livestack SHALL NOT ship a competing fleet supervision loop package once supervision moves to ZZOps.

#### Scenario: Single optional supervisor
- **WHEN** YakGrid runs without the optional ZZOps supervisor
- **THEN** model/capacity leases and jobs still operate and no Livestack `fleetd` supervisor starts
