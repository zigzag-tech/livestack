## 1. Reproduce the handover

- [x] 1.1 Reproduce a partial startup with staggered real HTTP peers and the production observer endpoint.
- [x] 1.2 Cover same-view evidence, busy or failed peers, overlapping readers, malformed settings and the deadline.

## 2. Control initial publication

- [x] 2.1 Require fresh measured classes for a configured observer without changing admission, repeated reads or steady state.
- [x] 2.2 Verify the focused and adjacent tests, validate the change and document rollout.
- [ ] 2.3 Confirm release fidelity, registration and discovery for the intended observer.

Eight initial failures included a successful partial HTTP response before the second registration. After restricting the declaration to explicit observers, all 36 focused checks, 1,237 service checks with 13 subtests and 306 additional checks passed. A separate reproduction with the deployed broker interface passed 36 focused and 72 adjacent checks.
