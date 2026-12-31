## Why

The observer renews warm workers while slower probes are still running. A language worker reporting an empty resident set can serve a cold start, yet its descriptor is only refreshed at hard expiry. Two consecutive choices of the same cold target succeeded before a third request was rejected with capability_pending. The failing fleet view was generated 15.005 seconds after the first cold view. The route records do not include the observer's internal scheduling times.

## What Changes

Extend the single observer's early read schedule to an explicitly unloaded, measured language worker. The separation of membership, residence and capability in `_plans/fleet-broker.md` and `_plans/peer-membership.md` still applies. The assumption that a positive warm response is the only useful observation to renew is stale. The router continues to apply all its rules.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `harmony-llm-routing` — maintain fresh evidence for cold language workers.

## Impact

Observer read timing only. No new engine load, automatic retry, alternate endpoint, lease, ledger schema or change to host dispatch. Test real cold, warm, failed and reserved transitions on isolated loopback before release.
