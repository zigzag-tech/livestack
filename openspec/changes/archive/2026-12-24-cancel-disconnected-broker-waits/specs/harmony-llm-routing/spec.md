## ADDED Requirements

### Requirement: A disconnected completion releases local placement

After reading a completion or chat body the node SHALL cancel its pending broker admission connection and stop its admission retries when the caller disconnects. It SHALL also cut the connection on task cancellation. A disconnect observed before engine submission SHALL prevent new inference work and produce one HTTP 499 demand outcome with elapsed waiting time. A connected caller SHALL retain its existing refusal, grant and wait allowance.

#### Scenario: A disconnected caller is ahead of a live request

- **WHEN** the first caller leaves while a cold placement waits inside the broker
- **THEN** the broker observes the closed connection, releases the wait and lets the live request advance without waiting for the first caller's allowance

#### Scenario: The caller departs before a retry or another placement

- **WHEN** the caller disconnects during a retry delay or a new admission after an eviction
- **THEN** no further placement starts, any held queue slot is released and the request records abandonment

#### Scenario: A caller remains connected

- **WHEN** the broker gives a definitive refusal or an ordinary grant
- **THEN** the proxy handles that answer without extra attempts or a different target
