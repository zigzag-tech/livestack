## ADDED Requirements

### Requirement: Reserved engine slots serve bounded text jobs

A worker MAY declare a bounded response reserve smaller than its engine slot count. The worker SHALL admit only validated single, non-streaming, text-only chat requests with explicit output and bounded input to this capacity. All requests SHALL count against the full engine maximum. Other requests SHALL also count against a separate ceiling equal to that maximum minus the reserve. Neither caller identity nor any client declaration SHALL confer eligibility. Missing configuration SHALL preserve existing capacity behavior. Invalid declarations SHALL be rejected.

#### Scenario: Long work saturates general capacity

- **WHEN** three long jobs occupy a five-slot unit with two reserved slots and another long job is waiting
- **THEN** a bounded background job can use the fourth slot and another unaged background job cannot take the last slot
- **AND** a bounded interactive job can use that last slot without resubmitting or changing any request

#### Scenario: Releasing capacity

- **WHEN** a slot is released or a waiting job is cancelled or expires
- **THEN** the highest-urgency eligible waiter is served first with FIFO among equals
- **AND** the original waiting bound, aging, cancellation and deadlines apply

#### Scenario: Ordinary traffic and misleading inputs

- **WHEN** a call streams, includes non-text content, lacks a single valid cap, requests multiple outputs or exceeds the input allowance
- **THEN** the worker cannot count it as bounded text work and ordinary background traffic still leaves room for a general interactive call

#### Scenario: A router compares different jobs

- **WHEN** a worker reports protected capacity, ordinary saturation and spare physical slots
- **THEN** the router and worker distinguish the offers for bounded and ordinary calls without changing the measured total, urgency, hard filters, attempt limit or request body
