## ADDED Requirements

### Requirement: Classifier output estimates follow the question contract

For a classification request with a nonempty bounded question map the request router SHALL price one output token per question. It SHALL pass that estimate to initial and subsequent placement, outstanding sends and the route record. This estimate SHALL NOT alter the request body, queue eligibility, regions or model constraints. The normal chat estimate SHALL remain unchanged.

#### Scenario: A saturated fast worker competes with an idle worker
- **WHEN** a one-question classifier request can finish sooner on the idle compatible worker
- **THEN** placement prices one output token and the route receipt records that count
- **AND** the backlog estimate for the chosen worker accounts for that same request

#### Scenario: Several decisions are transported together
- **WHEN** a classifier request contains three questions
- **THEN** its output estimate is three regardless of how many choices each question offers

#### Scenario: An ordinary chat shares the endpoint family
- **WHEN** a chat completion supplies an output limit or leaves it unspecified
- **THEN** its estimate follows the existing chat contract, even if its body contains a questions field
