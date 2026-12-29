## ADDED Requirements

### Requirement: Fit advice respects the host device lease

Live unit planning SHALL use the target host's lease evidence before recommending immediate placement or eviction. It SHALL distinguish a device in an active lease state from missing authority and from physical capacity. Requests SHALL NOT change placement, reveal lease identities or choose network destinations. Both HTTP and MCP SHALL use the same rule with bounded work per request.

#### Scenario: Enough memory on a held device

- **WHEN** an otherwise fitting card is draining, exclusive or expired and draining
- **THEN** the planner names the lease block, recommends no victims and leaves other cards independently eligible

#### Scenario: The host releases the card

- **WHEN** a later plan receives a verified empty active set from the host
- **THEN** the normal physical fit and protected-resident checks apply again

#### Scenario: No trusted lease answer

- **WHEN** a live plan cannot establish the target host's lease state
- **THEN** it withholds positive advice and explicitly names missing evidence
- **AND** neither a node's advertised URL nor a caller-provided address can supply the answer
