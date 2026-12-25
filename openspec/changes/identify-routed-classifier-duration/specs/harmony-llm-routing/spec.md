## ADDED Requirements

### Requirement: Routed duration has a distinct wire identity

A worker SHALL publish the successful routed single-question duration using the cohort `routed_single_classifier`. A reader SHALL accept only this cohort as a routed duration, in addition to all existing checks. The request flag SHALL NOT establish the provenance of a measured duration.

#### Scenario: An older worker advertises a plausible pooled duration

- **WHEN** a request for one label encounters a timely, revision-matched observation from a worker with the cohort `single_classifier`
- **THEN** neither placement nor pending sends shall apply that observation

#### Scenario: Updated participants

- **WHEN** a worker advertises a valid routed duration to an updated router
- **THEN** only eligible single-question calls can receive the existing bounded adjustment
