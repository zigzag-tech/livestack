## Why

Umbrella task 9.3 compares diagnostic and workload transfer fixtures (resume and expired grants),
shares only matching transport logic, and proves storage namespaces remain isolated.

## What Changes

- Add `node-py/tests/test_transfer_namespace_9_3.py` covering expired-grant PUT runtime refusal (410, grant stays `expired`, repeated PUT still 410), explicit `owner` namespace-injection field refusal (403 for an authorized grant principal, zero grant rows), wrong-digest capability binding (403 `issued` unchanged), and capability misuse on benchday-style `uploads/...` or claim paths (never 2xx, grant not consumed).
- Run existing workload grant and resumable route/transport suites as attached comparison fixtures. No workload transfer authority, CAS store or protocol behavior changed.
