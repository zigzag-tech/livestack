# Charge disk pressure to the right attempt

## Why

A native activation test exited zero and wrote its expected tiny artifact twice. The authority failed the job each time after measuring 343 or 484 MiB of growth on a filesystem shared by other jobs. The declared disk allowance was 64 MiB. Two statvfs samples cannot identify the writer.

## What Changes

Keep the volume measurement and the current limit policy. Before charging a completed isolated native job for a volume increase, check whether its entire retained attempt directory can account for that charge. Keep a hard bound on the extra work. Leave incomplete or unsupported cases under the current decision.

## Capabilities

### New Capabilities

- `workload-disk-attribution` distinguishes a whole-volume observation from evidence that a finished attempt reached its own limit.

## Impact

Linux execution receipts and local worker completion, including restart recovery. No change to requested resources, deadlines, executable permissions, live placement or authority protocol.
