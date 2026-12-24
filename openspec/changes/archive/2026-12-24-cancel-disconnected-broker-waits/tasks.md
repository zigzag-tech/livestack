## 1. Reproduce

- [x] 1.1 With real sockets, demonstrate that a disconnected completion leaves its placement pending in the prior version and show the live control.

## 2. Implement

- [x] 2.1 Propagate cancellation to the local admission transport and stop admission retries on disconnect.
- [x] 2.2 Cover eviction re-admission, elapsed wait accounting, task cancellation and the grant race without changing ordinary replies.

## 3. Verify

- [x] 3.1 Run the focused and related node tests and strict spec validation.
- [x] 3.2 Verify the release boundary and measure operational outcomes on deployed workers.

The old facade left the host broker waiting past the two-second disconnect check. With the fix a real loopback request disappears within that bound, a live waiter advances and the connected control still receives its refusal. The isolated node suite passed 636 checks and 13 subtests. The change validates strictly and all 22 current specs pass standard validation. Six unrelated archived Purpose placeholders still warn under global strict validation.

## Operational check, December 24 UTC

Three serving workers and the regional entry router reported the cancellation revision after guarded activation. In an hour on the worker with protected capacity, two requests ended in HTTP 499 among 46 recorded completions. Both reported zero queue wait. Both request identities matched the worker's engine-disconnect branch, after admission, at 49.7 and 59.8 seconds. The other 44 completed successfully.

This observation does not measure time saved by cancellation during placement. No disconnect in that interval could be attributed to a pending placement. The two-second bound was exercised with actual sockets in isolation. The field observations identify an additional latency risk when several requests share an engine.
