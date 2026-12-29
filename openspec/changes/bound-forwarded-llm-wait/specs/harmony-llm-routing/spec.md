## ADDED Requirements

### Requirement: Explicit LLM waiting is shared across dispatch attempts

The public router and a forwarding node SHALL treat a positive explicit JSON queue allowance as a single allowance across pre-response LLM dispatch attempts. Each later attempt SHALL receive at most the remainder after elapsed dispatch time. When the allowance is exhausted, no new waiting attempt may start. This requirement SHALL NOT add a retry, change the request identity or apply the queue allowance as an inference or response streaming deadline.

#### Scenario: Partial allowance after a cold refusal

- **WHEN** an eligible pre-response retry follows an admission refusal that used part of the positive wait
- **THEN** the next receiver is offered at most the remaining wait and the same model, urgency and request identity

#### Scenario: No time remains after a refusal

- **WHEN** an existing attempt consumes the positive wait and returns a refusal
- **THEN** the router preserves the observed refusal and dispatch evidence without another waiting attempt

#### Scenario: A request is accepted

- **WHEN** an accepted inference takes longer than its queue allowance to finish
- **THEN** the allowance does not cut off its answer or cause a replay

#### Scenario: Immediate dispatch or a non-LLM request

- **WHEN** a caller gives a zero allowance, omits the field or routes another service
- **THEN** dispatch preserves the caller's existing wait and payload semantics
