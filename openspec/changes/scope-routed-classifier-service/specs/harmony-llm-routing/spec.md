## ADDED Requirements

### Requirement: Routed classifier timing follows successful single questions

A worker SHALL publish classifier placement duration using only local successful one-token service for one routed question with a verified classifier answer. A local queue MAY continue to learn from other complete local service. The placement estimate SHALL preserve the existing bounds on age, sample size, revision and duration. A missing placement sample SHALL NOT be fabricated from direct traffic.

#### Scenario: Local cache hits dominate the worker

- **WHEN** a worker has many fast direct requests or multi-question calls and fewer than twelve qualifying routed single questions
- **THEN** the local queue can still price short service and the placement observation remains absent

#### Scenario: A valid routed answer

- **WHEN** twelve qualifying questions each complete with one successful local engine slot and a valid classifier answer
- **THEN** the placement observation reflects only these durations and excludes wait time and other slots

#### Scenario: A slot completes but classification fails

- **WHEN** the answer fails validation, the caller leaves, the worker redirects, or a correlation is missing or ambiguous
- **THEN** the request contributes no placement duration and its temporary correlation cannot be reused
