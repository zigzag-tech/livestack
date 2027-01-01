## ADDED Requirements

### Requirement: Admission reports an exhausted queue wait before inference

When an explicit positive chat wait expires behind earlier host work, the host broker SHALL distinguish that ungranted result with a stable code. When the corresponding request deadline is exhausted and the broker proves no grant, the language facade SHALL report HTTP 429 with the existing `queue_deadline_exceeded` error. It SHALL preserve the original request accounting without recording inference, loading a unit or starting a new attempt on this path. Clock time or refusal text alone SHALL NOT establish that outcome.

#### Scenario: A cold request expires behind the head

- **WHEN** the host retains an older request ahead of a cold chat request until the latter exhausts its explicit wait
- **THEN** the blocked caller receives the typed queue deadline, the head keeps its place, and the demand record carries the refusal without an engine slot

#### Scenario: A planner cannot place the request

- **WHEN** the planner declines placement, the broker omits the code, or the reply includes contradictory grant evidence
- **THEN** the language facade does not reclassify that reply as proof of a queue deadline

#### Scenario: An explicit deadline has not expired

- **WHEN** the request has no positive explicit wait or has time remaining
- **THEN** no host queue deadline is attributed to it by the language facade
