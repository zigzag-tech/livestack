## MODIFIED Requirements

### Requirement: Short background waits may use observed remaining service

For validated bounded text arriving at an occupied unit the local queue MAY revise an excessive wait estimate using earlier completed service at that same unit. A revision SHALL require a multi-slot engine without a reserved subpool, no pending tickets, explicit active estimates and a positive remaining allowance. The queue SHALL consider the second free slot for background work with at most ten seconds left, retaining the last interactive slot. For normal and interactive work it SHALL consider the first free slot only for a routed single-question, one-token classifier with a valid local receipt with at most thirty seconds left. In both cases it SHALL retain at least one eighth of the caller's remaining allowance as forecast margin. The ticket SHALL use the original deadline, capacity and urgency order. Any comparison SHALL be observable with the original and revised waits in the request's demand record.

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

#### Scenario: A bounded classifier needs one real vacancy

- **WHEN** the first predicted vacancy exceeds a normal or interactive classifier's thirty-second budget and a supported estimate fits within 26.25 seconds
- **THEN** the classifier can hold one ordinary ticket and cannot start until a real slot opens in priority order
- **AND** ordinary completions, multi-question requests, unverified origin headers and requests outside the validated classifier contract retain their original admission rules

#### Scenario: Earlier work or an interrupted caller

- **WHEN** a bounded classifier encounters a pending ticket or its caller departs before an actual grant
- **THEN** the comparison cannot bypass the earlier queue or leave a ticket behind
- **AND** neither the calling budget nor the number of attempts can increase
