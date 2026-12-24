## ADDED Requirements

### Requirement: Calibrate short local service estimates with completed observations

A serving node SHALL retain at most 64 groups of 96 successful local service durations for one hour, separated by unit and exact output-token limit. Only fully consumed single-output non-streaming requests with an explicit limit of 1 through 256 tokens and a successful HTTP 200 response may contribute. When measured speed exists and at least twelve such samples remain, the node SHALL charge the nearest-rank 90th percentile if its existing decode-based service estimate exceeds twice that duration. Otherwise pricing SHALL remain unchanged. The local explanation and the demand ledger SHALL identify the price source and evidence count. Service prediction SHALL leave the caller budget, output limit, model, and real slot ownership intact.

#### Scenario: Measured responses finish well inside their token limit

- **WHEN** a unit whose twelve matching recent completions took four seconds each receives another identical limit with a 50 second decode estimate
- **THEN** the dry run and the queue use four seconds and expose the correction and sample count
- **AND** the original token limit reaches the engine

#### Scenario: Evidence is ineligible

- **WHEN** the only observations are old, from another unit or another limit, incomplete, unsuccessful, streamed or multi-output
- **THEN** the service prediction is unchanged and no such samples count as support

#### Scenario: An answer outlives its price

- **WHEN** a request continues running past a corrected estimate and a waiting request reaches its deadline
- **THEN** the waiting caller receives the ordinary deadline refusal, the running slot remains occupied and there is no alternate dispatch
