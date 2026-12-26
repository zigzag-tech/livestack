# Move fleet supervision loop from Livestack to optional ZZOps supervision

## Why

The `fleetd` wovine supervision loop (`@livestack/fleetd`) is optional fleet operator supervision, not part of YakGrid compute authority or Livestack stream libraries. It moved to ZZOps `packages/fleet-supervisor` in Group 5 task 5.7.

## What Changes

- Remove `fleetd/` from Livestack so there is exactly one owner of the supervision loop (ZZOps) and no duplicate supervisor package.
- YakGrid broker/model and workload services run without Livestack `fleetd` and without a Hub observation stream.
