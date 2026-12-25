# harmony-attempt-verification Specification

## Purpose
Check Harmony workload attempt authority, capacity recovery and replay of
completion receipts through bounded models and isolated implementations.

## Requirements

### Requirement: Finite attempt verification
The authority SHALL check bounded interleavings of expiry, reassignment, handler activation, cancellation, delayed completion, capacity release, worker return and receipt replay. Checks SHALL include deliberate defects and an observable successful replacement.

#### Scenario: Reassignment after a partition
- **WHEN** the first attempt expires, a second claims with the pinned handler and the old completion arrives
- **THEN** the obsolete result is rejected and replay of the accepted receipt survives restart

#### Scenario: Cancellation and delayed completion
- **WHEN** cancellation commits before a completion
- **THEN** the completion cannot reverse the cancellation

#### Scenario: A silent worker returns
- **WHEN** a worker remains silent past the cleanup window and returns
- **THEN** host capacity was available to a sibling during the absence and the returning worker still owes cleanup

#### Scenario: Fault controls
- **WHEN** a mutant bypasses fencing, release pinning, cancellation, cleanup retention or receipt identity
- **THEN** TLC reports its specified property violation and the same property holds in the fixed model

#### Scenario: The replacement's completion response disappears
- **WHEN** a replacement commits through a loopback relay, the relay loses its acknowledgement and the authority recovers
- **THEN** the direct retry retrieves the committed outcome, a further obsolete completion is refused and there are still only two attempts

#### Scenario: Authenticated Meshlink completion returns no receipt
- **WHEN** an isolated Meshlink attachment carries the replacement worker's completion to the fault proxy and the proxy loses the successful response
- **THEN** the authority refuses unauthenticated requests across the same tunnel, observes exactly one authenticated completion and serves the same receipt on direct replay
- **AND** the previous worker remains fenced before and after the replacement commits
