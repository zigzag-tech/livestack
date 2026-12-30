## Why

In a stopped private worker, deadline replacement during volume attribution changed the directory timestamp. A successful job was charged for over a gigabyte of unrelated activity. Rejecting evidence from a changing directory is correct. The worker's own deadline file must not be the change.

## What Changes

Once unit shutdown is proved, publish a local zero deadline and serialize it against in-flight writes. Continue remote renewal, loss detection and normal completion fencing until handoff.

## Capabilities

### Modified Capabilities

- `workload-disk-attribution` requires stable worker control files after execution stops.

## Impact

The execution guard continues to protect every running attempt. No new path, retained record, clock, remote operation or grace interval.
