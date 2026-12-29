## Context

Four background requests received one HTTP 429 each on the same three-slot worker. The router had expected a wait of 0–0.297 seconds. At the worker at least two jobs were running. One prediction for the service of a long job was over 100 seconds even though that job finished in 25 seconds. Reserving the last slot for interactive use was correct. Occupied time predictions were often far too high.

## Decisions

The queue for each model unit owns three in-memory cohorts. Each holds at most 96 observations, retained for one hour from completion and expired on use. Group explicit local decode estimates by [32, 64), [64, 128) and [128, 256) seconds. Observe only completed local HTTP 200 work outside the protected class. A release, forwarded reply, failure or disconnected stream supplies no sample. The samples contain only monotonic completion time and observed seconds. A restart empties them.

Consider the adjustment when a validated short background call with a remaining allowance in (0, 10] seconds would otherwise be refused for wait alone. Restrict it to a multi-slot engine with no separate protected subpool, no queued work and an explicit service estimate for every running job. Keep waiting bounds and admission checks. For each eligible slot, retain only earlier observations whose measured duration exceeds its current age. At 20 or more such observations use the nearest-rank 75th percentile if it is at most half the original estimate. Subtract elapsed time. An overdue, unpriced or unsupported estimate earns no reduction.

Background work needs two slots free. Compare the second earliest estimated vacancy against seven eighths of the remaining caller budget. Reserve that margin for other arrivals and error. A passing comparison allows the ordinary ticket to wait. Only actual releases and normal priority order may start it. A blocked ticket still expires at the initial deadline. A caller cancellation still removes it. Other urgencies, longer allowances, public forecasts, routing and class limits stay unchanged.

The serving facade writes the comparison in the existing bounded demand ledger, joined by the existing request ID. Include the original and revised estimates, supporting sample count and disposition. No caller content, remote identity or new durable store is needed. The broker still owns placement. Nothing retries a refused call.

## Risks and verification

The observed service labels span different workloads. Conservative support, the margin and the no-waiter restriction limit exposure. A new urgent arrival may consume an expected vacancy. Verify actual expiry and cancellation under that condition. Replay uses request start and elapsed queue timing only, ordered by observed completion before each prediction. Evaluate spare capacity separately from later arrivals. A hypothetical start earns no credit for display or selection.

Roll out to the observed worker through guarded, pinned delivery after queue and HTTP controls. Compare subsequent decisions, observed waits and timeouts. Revert with the previous guarded pin if the bounded estimate causes sustained deadline misses.
