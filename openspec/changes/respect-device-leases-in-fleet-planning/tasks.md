# Tasks

- [x] 1.1 Reproduce the leased-card false positive and a usable sibling in the fleet MCP suite. No placement or ledger write.
- [x] 1.2 Implement bounded target-host checks and distinct advice on both surfaces. Verify failure, batch, identity, privacy and release controls. No placement or ledger write.
- [x] 1.3 Run broker and MCP regression checks and validate the change. The advisory remains a read without placement evidence.
- [ ] 1.4 Verify the guarded rollout and compare the advisory with owner evidence. No model or lease action is part of this probe.

The initial three state controls all reported immediate fit. With owner evidence, the checks cover real SQLite lease creation, expiry and release, both API surfaces, one read per batch host, isolation from unrelated addresses, invalid and oversized answers and timeouts. The combined planner, placement, broker, reservation and lease selection passed 377 checks. These are read-only advisory tests.
