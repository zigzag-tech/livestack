## Why

A regional plan reported an 8 GiB proposal as fitting immediately on a 24 GiB GPU with 12.1 GiB physically free. Its owner host reported an exclusive device lease and zero available capacity. The probe was stopped before loading. The host authority in `_plans/fleet-broker.md` §1 still applies, but physical memory alone cannot establish whether the device is shared.

## What Changes

- Consult the host broker's active lease read for targeted unit planning. Keep both public planning surfaces aligned.
- Report a temporary lease separately from a physical shortage. Withhold positive advice on unavailable authority.
- Preserve trusted destinations and bound work. Do not expose lease identities or change admission.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `fleet-unit-placement` considers device leases in read-only fit advice.

## Impact

Fleet MCP, HTTP planning and the add-model runbook. No new service, database, lease mutation or model deployment.
