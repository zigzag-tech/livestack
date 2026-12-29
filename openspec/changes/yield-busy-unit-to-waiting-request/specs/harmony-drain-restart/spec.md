## ADDED Requirements

### Requirement: A busy unit yields to a more important waiting request

The planner SHALL ask a busy unit to yield when a waiting request can be placed only in its room. The unit SHALL be less important by declared priority, past its protection, and reported by its node as able to yield. The planner SHALL NOT count priority gained by waiting, and SHALL NOT evict the unit while it is busy.

#### Scenario: A steady stream holds the card
- **WHEN** an image request has waited past the unit's protection and the unit is never idle
- **THEN** new calls to the unit stop and admitted calls finish
- **AND** the unit is evicted once idle and the image request is placed

#### Scenario: The busy unit is more important
- **WHEN** the waiting request outranks the unit only because it has waited
- **THEN** the unit is not asked to yield

#### Scenario: The unit has no other warm copy
- **WHEN** no other host holds the unit on a ready node, or the only other copy is itself under a drain, or the fleet view is unknown
- **THEN** the unit is not asked to yield

### Requirement: A yield drain lives as long as its request

The broker SHALL hold the unit drain for the waiting request and SHALL close it when that request is granted, refused, times out or disconnects. The broker SHALL renew the drain only while the planner still asks for the unit. The drain SHALL lapse within 30 seconds without renewal and SHALL NOT exceed five minutes for one request.

#### Scenario: The request gives up
- **WHEN** the caller hangs up while the unit is finishing its work
- **THEN** the unit accepts new calls again

### Requirement: Callers of a drained unit reach its warm copy

A node SHALL NOT offer a drained unit that another host holds warm. It SHALL send an unrouted request to a warm copy and SHALL refuse a warm-routed one as stale before any response byte.

#### Scenario: A call arrives during the drain
- **WHEN** another host holds the unit warm
- **THEN** the call is served there

### Requirement: A refused eviction leaves no trace of an eviction

When a node refuses an eviction because the unit took new work, the broker SHALL keep the request waiting, SHALL drop the loads planned into that room, and SHALL NOT record memory as being released.

#### Scenario: A call wins the race
- **WHEN** a node answers 409 to an eviction
- **THEN** the request is deferred with that reason and planned again
