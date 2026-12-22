## 1. Reproduce

- [x] 1.1 Show an occupied queue, incorrect idle residence and an eviction during service. Exercise idle and waiting controls.

## 2. Implement

- [x] 2.1 Use slot occupancy for local and advertised activity and protect the final eviction and idle checks.
- [x] 2.2 Report running work in peer placements while keeping queue demand and explicit leases distinct.
- [x] 2.3 Keep the full quiet observation after a slow first probe, including in immediate refusal mode. Check that busy or changed dependencies still stop a restart.

- [x] 2.4 Release queued admissions when the requesting socket closes. Preserve drain fencing before reading the request and counting through completion.

## 3. Verify

- [x] 3.1 Verify concurrent release, stale plans, split placements, busy refusal, cancellation, idle handoff, and saved planning evidence.
- [ ] 3.2 Validate the affected suites and specifications. Deploy at a verified idle boundary and check the running service before archive.

On 2026-12-22 the original snapshot reproduced both evictions. Replaying all eight possible running counts within those combined totals protected the engines in all seven occupied cases. Zero running calls preserved both idle evictions. The isolated Qwen run showed busy for one serving slot, then two serving slots with one waiting, and idle after release at the node and host. The three failing queue tests, immediate-mode dependency timing test and four lost real socket disconnects passed after repair. The combined worker run passed all 770 cases.
