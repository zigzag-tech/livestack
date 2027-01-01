## Why

A regional router can reuse a socket within its three-second budget while the worker closes it before the next HTTP headers arrive. Two failures ended 12.133 and 12.150 seconds after earlier replies. Both had no matching worker dispatch. The current twelve-second bound cannot cover the measured delivery delays.

## What Changes

Complete the serving boundary described in section 4 of `_plans/yakgrid-engine-units.md`. The design omits the time a reused request can spend in transit. Give the worker's HTTP/1.1 listener a finite sixty-second window between replies and the first bytes of the next request. Preserve the router's idle interval, request budgets, single-dispatch semantics and stop guard.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `yakgrid-llm-routing` covers the longer measured relay delays.

## Impact

Language listener and TCP integration coverage. No model, data, route selection or protocol changes. The worker can retain idle sockets longer during normal operation.
