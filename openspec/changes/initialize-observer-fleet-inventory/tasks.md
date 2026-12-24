## 1. Test the startup boundary

- [x] 1.1 Demonstrate a missing unit on a cold HTTP read using a real loopback peer and compare with the ordinary snapshot.
- [x] 1.2 Exercise pending reads, unsuccessful peers, repeat access, empty rosters, a prior snapshot and a dispatching host.

## 2. Initialize the view

- [x] 2.1 Share one initial observation under the existing observer lock. Require a completed observation, return named pending status to overlapping readers and keep repeat requests cheap.
- [x] 2.2 Validate the delta and run the observer, routing and broker checks in isolation.
- [ ] 2.3 Verify release fidelity and field readiness during activation.

Five tests reproduced the cold view defect before the fix. The focused suite passed all 28 checks, the service suite passed 1,229 checks and 13 subtests, and 306 additional routing checks passed in isolation. A compatible pinned build passed the same 28 focused checks plus 64 additional checks. Field activation remains open.
