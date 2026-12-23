## ADDED Requirements

### Requirement: Warm LLM placement observes an explicit wait allowance

For a request specifying a JSON queue budget the LLM router SHALL carry the budget through first placement, explanation and default placement replay. Where every candidate in the finish-time comparison is warm and measured, and the normal winner would exceed that budget, it SHALL prefer a worker with a measured immediately available slot under the caller's urgency. It SHALL preserve all hard filters, model requirements, payload, queue budget and attempt limits. The bound applies to queue delay alone. A refusal SHALL be recorded as such.

#### Scenario: A quicker decode cannot start in time

- **WHEN** a caller allows ten seconds in the queue, a warm target has twelve seconds of estimated waiting and a two-second service estimate, and a second warm target can start now but has a twenty-second service estimate
- **THEN** placement and its explanation pick the second target and distinguish the queue and service components

#### Scenario: A full worker reports zero seconds

- **WHEN** the alternative has no free slot for this urgency, lacks queue evidence, or the winning target exactly meets the wait budget
- **THEN** the existing ordering is preserved

#### Scenario: The chosen worker refuses admission

- **WHEN** a worker answers HTTP 429 during LLM dispatch
- **THEN** the router passes the refusal back once, records the attempt as 429 and does not try another worker or trigger a load
