## ADDED Requirements

### Requirement: Guarded requester router archive activation

A guarded archive upgrade SHALL stage the selected revision independently of the running installation and verify the requested prior revision, unchanged launcher and routing settings, local loopback listener ownership and zero-unit role. It SHALL require a bounded quiet period and a fresh check for pending and connected inbound clients at cutover. Any missing evidence, concurrent change or busy deadline SHALL leave the prior installation active. A successful upgrade SHALL demonstrate a matching contract and revision and a route selecting a target.

#### Scenario: A reader is still connected
- **WHEN** a requester has an open HTTP or WebSocket connection or a pending accept through the deadline
- **THEN** the guarded update reports busy and leaves the source and service unchanged

#### Scenario: A reader timed out
- **WHEN** only upstream sockets remain on a verified zero-unit requester and the listener is quiet for the required interval
- **THEN** the installer may switch to the pinned revision
- **AND** the same guard cannot be used for a serving node or a broker
