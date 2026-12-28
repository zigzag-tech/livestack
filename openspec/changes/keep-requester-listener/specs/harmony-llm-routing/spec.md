## ADDED Requirements

### Requirement: A compatible requester retains its loopback listener

Guarded activation between compatible single-loopback Linux archive requesters SHALL keep the same listening socket and process across the verified image change. The guard SHALL retain its quiet checks and its existing bounded recovery on failure. It SHALL NOT retry traffic or force a second start after a failed handoff.

#### Scenario: An inbound connection arrives during startup
- **WHEN** a new connection reaches the listener after the previous application closes its acceptor and before the new application starts
- **THEN** the listener can queue the connection subject to the existing backlog and client timeout
- **AND** the ready application accepts it on the same socket

#### Scenario: The capability is missing or the copied listener is wrong
- **WHEN** a compatible source has no matching runtime capability or the new image inherits a different socket
- **THEN** the guard refuses success and never silently opens an alternative port or restarts the process a second time

#### Scenario: First installation
- **WHEN** the active managed archive predates listener preservation
- **THEN** the operator can use the existing quiet guarded restart for this transition and is told it can have a gap
