## 1. Verify a proposed placement

- [x] 1.1 Reproduce the two impossible positive verdicts through the HTTP and MCP surfaces. Cover pinned, busy, loading, duplicate and priority controls.
- [x] 1.2 Compute a lower bound on observed reclaimable space, expose priority, and document the verdicts.
- [x] 1.3 Check a fresh fleet snapshot against the earlier result, run planning and routing tests, and validate the specification.
- [x] 1.4 Verify the corrected read-only advisory on the installed service.

The earlier check failed 16 of the 35 HTTP/MCP controls. All 35 passed after the correction. The wider planning, catalog and routing suite passed 298 tests and 13 subtests. At 18:15 UTC the same fleet sample gave three impossible positive eviction suggestions with the old code. The corrected advisory declined all three for a low-priority 21.5 GiB inference trial. The occupied devices had 4.7, 3.2 and 3.4 GiB free with no eligible resident. An 8 GiB device remained permanently too small. The Apple device check still requires a separate host memory check and target-specific footprint.

At 18:26 UTC both installed advisory files matched the tested regional archive at 3a976070. The requester stayed at the existing 244ba085 pin. The regional selection passed 205 tests and 13 subtests. A live planning read with the original default-priority proposal now rejected both 24 GiB cards. One had 4.7 GiB free with no eligible residents, the other had 4.5 GiB free plus 1.5 GiB eligible. No model was loaded or displaced.
