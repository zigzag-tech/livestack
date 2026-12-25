## Why

The add-model advisory said a declared 21.5 GiB worker fit on an idle GPU with 23.3 GiB available. The host's default 2 GB reserve left about 21.44 GiB. The dry run allowed a configuration the host could not admit. The design in `_plans/fleet-broker.md` predates this advisory. Its division of responsibility still holds, and its description of an unimplemented fleet is stale.

## What Changes

Use the same default reserve as a host evaluating a proposed footprint. Report that assumption and preserve the distinction between a shortage and an impossible size. Compare the HTTP and MCP results to actual planner budgets.

## Capabilities

### Modified Capabilities
- `fleet-unit-placement` aligns device planning estimates with the default admission reserve.

## Impact

Dry-run reports and the add-model runbook change. There is no new capacity, reservation, admission policy or routing change.
