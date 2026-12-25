# Tasks

## 1. Evidence

- [x] 1.1 Join no-target refusers with fleet readiness and probe age.
- [x] 1.2 Reproduce a late ready observation behind an independent stalled server.

## 2. Fix

- [x] 2.1 Isolate independent observations with a bounded set of workers. Preserve canonical order, lease and routing behavior.
- [x] 2.2 Exercise success, slow and failed readers, backoff, aliasing, host serialization and cleanup.
- [x] 2.3 Check integrated services and quantify before and after behavior in an isolated environment.

## 3. Rollout

- [x] 3.1 Verify fleet rollout and compare live no-target observations including real chip traffic.

## 4. Keep status reads independent

- [x] 4.1 Reproduce a readiness descriptor stuck behind another server and a late failure in an overlapping view.
- [x] 4.2 Bound concurrent descriptors, preserve expiry and observe real availability without stale recovery.
- [x] 4.3 Prove a window of absent peers cannot monopolize descriptor slots ahead of a current sibling.

## Qualification on December 23

The delayed server test failed on the installed broker and passed after the change. Additional red controls exposed expired readiness after HTTP 503, disabled caching and a window of six missing peers. Real loopback endpoints confirmed one request per endpoint per eligible operation. With 50 endpoints, two returning HTTP 503, the installed controller took 1.46 seconds per stage versus 0.32 to 0.33 seconds with the six-slot windows across three paired runs. All runs had the same 48 successful results and 100 requests.

The source suite passed 547 tests and 13 subtests. The same change applied to the release package passed 355 tests, including all 13 new controls. Each controller reproduced 2,254 of 2,254 recorded plans on the same immutable snapshots. The release reader lacks host and reservation deserialization. The replay harness restored both fields and verified each input hash before comparing decisions. No production planner, placement weights, lease, or dispatch changes.

Measured responsiveness alone cannot establish that users received useful replies. The live check must still separate no-target errors, admission failures, confirmed empty suggestions and device delivery.

## Observer rollout

On December 23 at 10:53:11 UTC, NA observer revision 1596d1d8 was activated with the independently verified package and machine pin 6aa067c. The preflight required zero demand, operations, pending connections and quota usage, unchanged policy data, no leases, no reverse service dependencies and a recent access history containing only reads and announcements. The first preflight saw a new backlog and withdrew the staged pin. A fresh idle check preceded the actual handover. The observer took ten seconds to restart. An immediate process check raced identity initialization. A separate read confirmed the intended runtime, unchanged observer mode, identical policy source, continuous host broker and model service uptime and the three fresh model servers. Peer count recovered from nine seeds to 48 and then 50.

Six seconds after restart five one-token classifier calls on one fleet view returned HTTP 503 before any model attempt. Classification was deferred for two viewed turns. No 200-token chip request fell in that handover interval. Treat peer registration as a real readiness window at future handovers. This is a reason to minimize restarts even without demand in the operations register.

Before handover, membership sampling recorded all three model peers simultaneously outside the fresh window on 6 of 58 observations in 171 seconds, with a maximum age above 100 seconds. After discovery, 78 observations over 231 seconds and a second 158 over 472 seconds had all three fresh, maximum 39.4 seconds. In 80 separate fleet views over 395 seconds, at least one LLM node reported ready on every read. Median read time was 12.5 ms and maximum 4.09 seconds. Some reads still contained pending or non-resident peers. No stale successes were included.

The 200-token typed LLM route recorded 31 HTTP 200, four 429, one 499 and six no-attempt 503 responses out of 42 in 09:45–10:49 UTC. From handover to 11:16:12 UTC all 14 completed with HTTP 200. These are observational windows at different load. An HTTP 200 can be an abstention and cannot prove display or usefulness. The earlier native-policy and recording degradations were unchanged.
