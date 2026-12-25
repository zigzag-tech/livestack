## Why

The solver in `_plans/fleet-broker.md` section 4.2 originally ranked whole nodes. That description predates per-unit requirements and verified cold starts. Two isolated requests for a 9.1 GB Qwen trial were refused on a card with 12.7 GB free. The placement record charged 22.5 GB for a different trial on the same node.

## What Changes

- Restrict memory checks to units eligible for this request, including specialist requirements.
- Use the same evidence for filtering and the preference for free capacity. Preserve the exact failing unit in the decision record.

## Capabilities

### New Capabilities

### Modified Capabilities

- `harmony-llm-routing` applies each placement limit to eligible units.

## Impact

Pure fleet view ranking. Host admission, caller requirements, credentials, leases, resource budgets and model choice are unchanged.
