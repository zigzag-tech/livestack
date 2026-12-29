## ADDED Requirements

### Requirement: Short background waits may use observed remaining service

For validated bounded text arriving at an occupied unit the local queue MAY revise an excessive wait estimate using earlier completed service at that same unit. A revision SHALL be limited to a background request with a positive remaining budget of at most ten seconds, a multi-slot engine without a reserved subpool, no pending tickets and explicit active estimates. It SHALL retain the final interactive slot and at least one eighth of the caller's remaining allowance as forecast margin. The ticket SHALL use the original deadline, capacity and urgency order. Any comparison SHALL be observable with the original and revised waits in the request's demand record.

#### Scenario: Output allowance exceeds measured service

- **WHEN** two long requests are running on three slots and the predicted time to two free slots exceeds a short background request's ten-second allowance
- **AND** sufficient earlier service evidence supports two vacancies within 8.75 seconds
- **THEN** the request can wait once, consumes no slot until eligible, and starts only when two real slots are free

#### Scenario: Evidence belongs to other jobs

- **WHEN** a previous response was incomplete, forwarded, failed, from another unit, over an hour old or shorter than the elapsed time on the occupied slot
- **THEN** it supplies no support for reducing that slot's remaining wait
- **AND** a cohort holds at most 96 completions, with at least twenty applicable observations required for a reduction

#### Scenario: A forecast does not authorize execution

- **WHEN** another arrival keeps a waiting background request from starting until its deadline
- **THEN** the queue records the expiry, releases its pending place and starts no inference
- **AND** cancellation before the deadline also returns the place without a dispatch

#### Scenario: Unchanged refusal

- **WHEN** the caller has no wait budget, another ticket is queued, the work lacks bounded text proof or the revised estimate leaves insufficient margin
- **THEN** the existing refusal stands and no further attempt is made
