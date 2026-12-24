## Why

The serving proxy accounts for an accepted upstream status during teardown. If a reader disconnects or an upstream response is cut short after the headers, it can record success and teach a timing estimate from an incomplete response.

## What Changes

Account for the terminal outcome of each proxied response body in demand and route records. Keep partial measurements out of successful speed and occupancy observations. Release queue slots and open counters even when cleanup is interrupted.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `harmony-llm-routing` distinguishes an interrupted response from a complete delivery in local inference accounting.

## Impact

Only serving-node outcome accounting and its tests change. No request or response format, retries, model permissions, storage limits or client-visible statuses change.
