## ADDED Requirements

### Requirement: Private Docker storage evidence survives worker restart

A worker SHALL review a disputed final volume reading for a stopped rootless Docker attempt only with positive launch evidence of private Docker data, the original private directory and the same bounded evidence required for a native review. A successful review SHALL preserve the original exit code and classification independent of the disputed volume reading. Missing evidence, unsupported exits and shared or unresolved storage SHALL retain the original decision.

#### Scenario: Small private retry under unrelated growth

- **WHEN** an isolated Docker handler exits 75 with a final volume increase over its limit and the complete stopped workspace including Docker data is smaller than that limit
- **THEN** ordinary infrastructure retry semantics are preserved
- **AND** the original volume measurement and artifacts are retained

#### Scenario: Recovery and missing storage evidence

- **WHEN** a worker recovers an exit receipt without evidence of private data or cannot establish a complete below-limit footprint
- **THEN** the volume breach remains in force
- **AND** no unrelated resource or cleanup failure is suppressed
