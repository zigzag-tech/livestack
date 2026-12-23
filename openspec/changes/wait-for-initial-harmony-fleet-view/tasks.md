## 1. Make discovery readiness observable
- [x] 1.1 Reproduce premature success and first-request refusals with a delayed loopback broker.
- [x] 1.2 Share a bounded initial wait and require valid cached discovery for health when background refresh is active.
- [x] 1.3 Exercise refusal, cancellation, recovery, public redaction and enabled and disabled configurations.
- [x] 1.4 Validate routing tests, record evidence and submit for review.

The first loopback run reproduced three failures with refresh disabled as a passing control. A subsequent sweep exposed four streaming failures when a valid cached view existed. The four exact cases and both discovery and request-path suites passed after using the existing cache immediately. The combined run passed 635 tests plus 13 subtests. Standard validation passed all 22 current specs. The routing spec and proposal also passed strict validation. Seven unrelated existing specs still report strict warnings.
