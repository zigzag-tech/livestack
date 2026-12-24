## 1. Reproduce

- [x] 1.1 With real sockets, demonstrate that a disconnected completion leaves its placement pending in the prior version and show the live control.

## 2. Implement

- [x] 2.1 Propagate cancellation to the local admission transport and stop admission retries on disconnect.
- [x] 2.2 Cover eviction re-admission, elapsed wait accounting, task cancellation and the grant race without changing ordinary replies.

## 3. Verify

- [x] 3.1 Run the focused and related node tests and strict spec validation.
- [ ] 3.2 Verify the release boundary and measure operational outcomes on deployed workers.

The old facade left the host broker waiting past the two-second disconnect check. With the fix a real loopback request disappears within that bound, a live waiter advances and the connected control still receives its refusal. The isolated node suite passed 636 checks and 13 subtests. The change validates strictly and all 22 current specs pass standard validation. Six unrelated archived Purpose placeholders still warn under global strict validation.
