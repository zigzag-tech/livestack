## 1. Preserve admission and bounded evidence

- [x] 1.1 Demonstrate the blocked scan under the real broker with replayable action rows and a second admitted request.
- [x] 1.2 Implement bounded broker cleanup and protect reused evidence. Test concurrent plans, cleanup faults, recovery and unchanged replay.
- [x] 1.3 Exercise file, byte and age bounds plus the synchronous composition path. Verify snapshot, ledger, planner and broker coverage and validate the spec.

## 2. Ship and verify

- [ ] 2.1 Deliver through the repository workflow, verify the live guarded update, compare snapshot-to-grant times and check scoped chip outcomes.

### Local verification

With the storage sweep paused, the original broker timed out on the first result. Both decisions now grant and replay before cleanup resumes. Additional controls reproduce repeated scans on identical inputs and unsafe reuse of a staging name. All 18 snapshot tests and the broader 310-test snapshot, host, ledger, composition and planner run pass.
