## ADDED Requirements

### Requirement: Account for inference until the proxy finishes consuming the body

The serving node SHALL use completion of response body delivery through the proxy to distinguish complete inference from interruption. A disconnected reader or broken upstream body SHALL NOT produce successful demand, prime or speed observations, even after headers with a successful status. Teardown SHALL release the held slot and close the demand record exactly once.

#### Scenario: The reader leaves after the first chunk

- **WHEN** a caller closes a still running response after it has received data
- **THEN** the proxy records abandonment, releases its slot and excludes the incomplete response from speed and service measurements

#### Scenario: The engine truncates a successful response

- **WHEN** the upstream sends a successful status and ends before its declared length
- **THEN** the proxy records a transport failure and frees the slot

#### Scenario: A successful stream completes

- **WHEN** the engine finishes the body and the proxy has yielded all chunks
- **THEN** the normal success record and timing observations remain available
