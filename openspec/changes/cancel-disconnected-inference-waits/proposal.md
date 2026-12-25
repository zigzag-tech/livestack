## Why

On Dec 22 both routing and warm admission retained work after clients timed out. A peak sample on the shared router had all 64 pooled upstream connections open and 31 inbound sockets. Several routed node requests ended as 499 only around 600 seconds. A classifier for a short suggestion can wait behind work that has lost its reader. Socket counts alone cannot prove that a particular request has gone away.

## What Changes

Detect client disconnects after reading the request body and before response headers. Withdraw the corresponding text inference ticket and close an outstanding routed send. Record abandonment separately from capacity or model errors. Use a loopback reproduction with a known disconnect as the control.

## Impact

The inference router, local warm and ordinary engine queue waits and their regression tests. No new retry, change in model, added capacity, or change to caller wait limits.
