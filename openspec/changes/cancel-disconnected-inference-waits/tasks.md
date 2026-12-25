## 1. Withdraw abandoned work

- [x] 1.1 Reproduce a closed client staying queued directly and through the router. Confirm a live control succeeds.
- [x] 1.2 Propagate disconnects to the serving queue, release in-flight accounting and record a named outcome.
- [x] 1.3 Prove resource cleanup under cancellation races and recheck normal routing, queue and streaming behavior.

## 2. Release

- [ ] 2.1 Roll out through guarded service changes and measure observed wait and error outcomes.

On Dec 22 the real HTTP socket controls reproduced abandoned tickets before the change, including a forwarding facade that kept its own request alive. Closing the first of two callers now withdraws its ticket while the sole slot is held. The live caller receives the only answer. Direct, router, classifier loopback and peer paths record 499 as abandoned. Queue time and the unit are preserved. The shared pool remains usable. A cancellation at the instant of a grant releases the slot once. The combined routing, queue, classifier, streaming and engine suite passed 350 checks with no skips on an isolated worker.
