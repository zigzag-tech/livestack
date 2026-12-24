## 1. Test the startup boundary

- [x] 1.1 Demonstrate a missing unit on a cold HTTP read using a real loopback peer and compare with the ordinary snapshot.
- [x] 1.2 Exercise pending reads, unsuccessful peers, repeat access, empty rosters, a prior snapshot and a dispatching host.

## 2. Initialize the view

- [x] 2.1 Share one initial observation under the existing observer lock. Require a completed observation, return named pending status to overlapping readers and keep repeat requests cheap.
- [x] 2.2 Validate the delta and run the observer, routing and broker checks in isolation.
- [x] 2.3 Verify release fidelity and field readiness during activation.

Five tests reproduced the cold view defect before the fix. The focused suite passed all 28 checks, the service suite passed 1,229 checks and 13 subtests, and 306 additional routing checks passed in isolation. A compatible pinned build passed the same 28 focused checks plus 64 additional checks. Field activation remains open.

The pinned observer passed exact replay for 2,377 plans before activation. At first contact the roster contained nine seeds. The first observed registration for the embedding service appeared 2.74 seconds later. The first successful read for that service followed 5.21 seconds later. All four embedding targets and the two previously available language workers were ready 18.32 seconds after listening.

One language request was refused while dynamic registrations were incomplete. A subsequent request reached the model. This is a separate handoff problem. Observing the known roster cannot establish readiness for registrations that have yet to arrive.
