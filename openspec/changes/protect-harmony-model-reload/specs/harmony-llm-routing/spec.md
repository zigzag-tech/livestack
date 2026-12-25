## ADDED Requirements

### Requirement: Local restart preserves reload capacity

A direct local harmony-llm restart SHALL require recent evidence from the corresponding host broker that the worker's resident models with declared RAM needs can reload. The guard SHALL account for each resident model's measured holdings only against that model's claim. A busy or leased host SHALL keep its running model. Insufficient or unreadable capacity SHALL prevent dispatch, including when the evidence changes during a drain.

#### Scenario: Memory belongs to running jobs

- **WHEN** a model requires 24 GiB and its process holds 5 GiB while the broker reports only 11 GiB free
- **THEN** the guard refuses before opening a node drain even if the worker queues are empty and OS available memory exceeds 24 GiB

#### Scenario: The budget changes after fencing

- **WHEN** an earlier check passed and the latest check shows a shortfall, new lease, missing resident or expired evidence
- **THEN** the guard leaves the process running and cancels only its own fence

#### Scenario: A measured reload fits

- **WHEN** every resident claim is covered and a fresh unleased local advert reports sufficient free bytes after reservations
- **THEN** the existing quiet and restart checks can succeed without new placement or reservation
