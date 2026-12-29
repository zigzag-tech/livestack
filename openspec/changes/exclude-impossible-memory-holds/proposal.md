# Exclude impossible memory holds

## Why

A chip verification request for 4 GiB was refused with 46.6 GiB available, 1 GiB reserved, 18.3 GiB outstanding from running attempts, 16.8 GiB for service spikes and 62 GiB charged in the placement round. This leaves a displayed balance of −51.5 GiB. A second sample charged the same 62 GiB. The summaries include waiting holds and new assignments together. They cannot tell us which jobs caused either result.

The resource check uses an admission-time memory claim on a measured host. A waiting job can hold resources on that host using a different capacity test based on the declared minimum. This can reserve resources for a job that cannot run even when every other job finishes.

## What Changes

Apply the same measured claim and worker ceiling to hold eligibility. Also require enough physical memory after the fixed reserve. Keep holds for jobs waiting on transient pressure or running work. Keep admission limits, queue order and priority unchanged.

## Capabilities

### Modified Capabilities

- `workload-placement` clarifies the capacity needed to hold a measured host.

## Impact

Local workload authority planning, isolated SQLite tests and read-only evidence. No worker, protocol, database or handler configuration changes.
