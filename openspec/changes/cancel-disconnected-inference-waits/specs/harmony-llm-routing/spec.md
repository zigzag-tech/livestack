## ADDED Requirements

### Requirement: Abandoned inference waits release capacity

After the body is consumed, the HTTP router and the inference node SHALL observe disconnects for chat, completion and classification callers while waiting for an upstream response or a local execution slot. A disconnected reader SHALL end its own wait before its remaining queue or proxy budget expires, record a distinct 499 outcome, release its own resources and leave unrelated callers, priority, retries and deadlines unchanged.

#### Scenario: Waiting caller closes the connection
- **WHEN** a warm routed request is queued behind an occupied slot and the original client disconnects
- **THEN** the router closes the upstream request and ends its send accounting
- **AND** the node removes the ticket without waiting for the slot or executing the request

#### Scenario: Concurrent reader stays connected
- **WHEN** another request waits for the same unit and remains connected
- **THEN** the server grants it service in queue order once a slot becomes free
- **AND** the upstream connection pool remains usable

#### Scenario: Cancellation coincides with acquisition
- **WHEN** caller cancellation races a newly acquired slot or response
- **THEN** ownership either passes to normal serving or is released by cancellation exactly once
