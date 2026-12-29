# Tasks

- [x] 1.1 Reproduce the leased-card false positive and a usable sibling in the fleet MCP suite. No placement or ledger write.
- [x] 1.2 Implement bounded target-host checks and distinct advice on both surfaces. Verify failure, batch, identity, privacy and release controls. No placement or ledger write.
- [x] 1.3 Run broker and MCP regression checks and validate the change. The advisory remains a read without placement evidence.
- [x] 1.4 Verify the guarded rollout and compare the advisory with owner evidence. No model or lease action is part of this probe.

The initial three state controls all reported immediate fit. With owner evidence, the checks cover real SQLite lease creation, expiry and release, both API surfaces, one read per batch host, isolation from unrelated addresses, invalid and oversized answers and timeouts. The combined planner, placement, broker, reservation and lease selection passed 377 checks. These are read-only advisory tests.

December 25, 2026. A pinned regional observer passed 361 checks. Replaying the running and candidate builds against the same 1,227 stored plans produced identical answers with zero missing snapshots. The guarded change began with zero active reservations, admissions or transfers. After restart the MCP planner reported `blocked_by_lease` on the exclusive card and `fits_now` on a free peer, matching the owners. No trial unit was registered and no lease was requested or changed. The ordinary caller still matched its declared units. This verifies the observer. Other brokers have their own upgrade schedule.
