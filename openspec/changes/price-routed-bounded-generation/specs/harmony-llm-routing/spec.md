## ADDED Requirements

### Requirement: Measured warm service for bounded generation

An LLM serving node MAY publish a 90th-percentile elapsed service estimate for bounded text chat with an output allowance of exactly 200 tokens. It SHALL use only locally completed warm routed requests of that shape, with successful status and a verified positive completion count within the limit. An observation SHALL represent 12 through 96 samples from the last hour in one serving process, expire before any included sample leaves that hour and no later than 15 minutes after its last sample, and carry its cohort and revision. The group SHALL share the existing 64-group bound.

#### Scenario: A short response finishes well before the allowed maximum

- **WHEN** an existing finish comparison prices a matching bounded request against a warm target with valid measurements for the same model revision
- **AND** twice its observed 90th percentile is strictly less than first token plus decode time
- **THEN** ranking may use that duration as service in place of first token plus decode, independently of measured queue wait
- **AND** the route and replay evidence identify the observation and the charge without storing content or changing the request

#### Scenario: Uncertain or ineligible observations

- **WHEN** an observation is missing, expired, mismatched, malformed, too small a sample, or derived from an interrupted, cold, remote or unbounded request
- **THEN** it cannot qualify for this service adjustment
- **AND** different requests, cold targets, classifiers and ordinary work retain their prices, eligibility, budgets and attempt limits
