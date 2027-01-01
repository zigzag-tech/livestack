## MODIFIED Requirements

### Requirement: The serving listener allows bounded connection reuse across delayed links

The language HTTP listener SHALL keep a completed connection available for a reused request whose next headers reach the worker within fifty-one seconds of finishing the response and SHALL expire idle connections with a configured timeout of sixty seconds. This SHALL NOT extend request or shutdown deadlines, change routing eligibility or add a second dispatch.

#### Scenario: The next request is already in transit

- **WHEN** a pooled router receives one response late, reuses the stream within its three-second pool interval and the worker receives the next request up to fifty-one seconds after the first response
- **THEN** the worker processes that request once and records its own request ID, including when the application returns a refusal

#### Scenario: The client leaves the connection empty

- **WHEN** the worker finishes a response and a connected client sends no further request
- **THEN** the listener closes the idle socket after the sixty-second interval without admitting any further work
