## Why

The host broker design in `_plans/fleet-broker.md` keeps residency authority on each host. The pressure rule in the planner assumed an oversize recent load could always be removed after its floor. A busy speech service rejected that eviction with HTTP 409. A request for a different, empty card waited 25 seconds through 23 planning failures and received HTTP 503.

## What Changes

- Preserve a recent load that is actively serving, holds leases or is still arriving during pressure relief.
- Leave the measured shortage charged, including the established residents on that device. A separate device can still be planned normally.
- Reconcile against fresh evidence of idleness. Keep ordinary admission priorities and the broker's commit and dispatch checks.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `measured-footprints` defines how the pressure rule handles an active arrival.

## Impact

The pure planner and its tests. No persistent state, extra service, placement override, or synthetic grant.
