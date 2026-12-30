## Why

A real isolated Docker handler exited with code 75 and provided its artifact. An unrelated increase on the shared volume can turn that retry into a terminal disk failure. The [worker verification](https://benchday.app/work/wi-12cdd165-e122-5633-8754-0d1608472c39) reproduced this twice with 78 MiB and 155 MiB volume increases against a 64 MiB declaration. Native workspace review currently excludes this backend.

## What Changes

Extend the existing post-stop disk review to a positively identified private Docker data directory. Keep the exit code, ordinary artifact rules, retry policy and resource caps. Leave persistent cache and ambiguous evidence out of scope.

## Capabilities

### Modified Capabilities

- `workload-disk-attribution` covers Docker attempts with private data and clear termination.

## Impact

The worker records one flag with the live assignment. The original volume observation is retained. No server change or new job request field.
