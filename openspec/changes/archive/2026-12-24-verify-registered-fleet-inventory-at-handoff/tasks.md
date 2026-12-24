## 1. Reproduce the handover

- [x] 1.1 Reproduce a partial startup with staggered real HTTP peers and the production observer endpoint.
- [x] 1.2 Cover same-view evidence, busy or failed peers, overlapping readers, malformed settings and the deadline.

## 2. Control initial publication

- [x] 2.1 Require fresh measured classes for a configured observer without changing admission, repeated reads or steady state.
- [x] 2.2 Verify the focused and adjacent tests, validate the change and document rollout.
- [x] 2.3 Confirm release fidelity, registration and discovery for the intended observer.

Eight initial failures included a successful partial HTTP response before the second registration. After restricting the declaration to explicit observers, all 36 focused checks, 1,237 service checks with 13 subtests and 306 additional checks passed. A separate reproduction with the deployed broker interface passed 36 focused and 72 adjacent checks.

The running and staged observers reproduced the same 138 decisions across two replay windows. The isolated service change proceeded with no active leases, work, demand or pending admissions. The listener explicitly reported pending registration before the first successful sample contained both declared classes, 9 seconds into the switch. Four embedding and two resident language services were present by 22 seconds. All 48 subsequent checks over 195 seconds reported the four embedding services ready. The declaration check and live model matches agreed on both classes.

No discovery error occurred among 26 requests starting in the first 21.4 seconds, but 9 received admission refusals. Eight of those saw only one eligible language service during registration. Refusals also occurred before and after the switch. This check established class availability. It did not establish spare capacity, complete membership on first publication, or an improvement in end-user latency.
