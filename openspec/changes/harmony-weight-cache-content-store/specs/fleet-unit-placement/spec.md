# Fleet unit placement

## ADDED Requirements

### Requirement: Weights are fetched on demand

A host broker SHALL fetch a placed unit's weights from the content store into a bounded, content-addressed cache before it reserves cards for the load. A fetch failure SHALL be a refusal with a reason.

#### Scenario: Cached weights cost no fetch

- **WHEN** two hosts qualify and one already holds the weights
- **THEN** that host's fetch cost is zero in the ranking
