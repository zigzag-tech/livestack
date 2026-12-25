## Why
On 23 December the chip router restarted with no active readers and passed a liveness check. Six requests received HTTP 503 before worker selection. Its first discovery request was still in progress. Routing resumed without a configuration change.

## What Changes
- Let concurrent requests share one bounded wait for the first usable background view.
- Report a named readiness failure while no such view exists. Keep the configured health-kind check and public redaction.
- Stop the refresh workers at application shutdown.

## Capabilities
### New Capabilities
### Modified Capabilities
- `harmony-llm-routing`

## Impact
Requester process startup, health and isolated router tests. No new broker calls, placement choices, authorization or settings.
