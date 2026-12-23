# Tasks

## 1. Evidence

- [x] 1.1 Join no-target refusers with fleet readiness and probe age.
- [x] 1.2 Reproduce a late ready observation behind an independent stalled server.

## 2. Fix

- [x] 2.1 Isolate independent observations with a bounded set of workers. Preserve canonical order, lease and routing behavior.
- [x] 2.2 Exercise success, slow and failed readers, backoff, aliasing, host serialization and cleanup.
- [x] 2.3 Check integrated services and quantify before and after behavior in an isolated environment.

## 3. Rollout

- [ ] 3.1 Verify fleet rollout and compare live no-target observations including real chip traffic.

## 4. Keep status reads independent

- [x] 4.1 Reproduce a readiness descriptor stuck behind another server and a late failure in an overlapping view.
- [x] 4.2 Bound concurrent descriptors, preserve expiry and observe real availability without stale recovery.
- [x] 4.3 Prove a window of absent peers cannot monopolize descriptor slots ahead of a current sibling.

## Qualification on December 23

The delayed server test failed on the installed broker and passed after the change. Additional red controls exposed expired readiness after HTTP 503, disabled caching and a window of six missing peers. Real loopback endpoints confirmed one request per endpoint per eligible operation. With 50 endpoints, two returning HTTP 503, the installed controller took 1.46 seconds per stage versus 0.32 to 0.33 seconds with the six-slot windows across three paired runs. All runs had the same 48 successful results and 100 requests.

The source suite passed 547 tests and 13 subtests. The same change applied to the release package passed 355 tests, including all 13 new controls. Each controller reproduced 2,254 of 2,254 recorded plans on the same immutable snapshots. The release reader lacks host and reservation deserialization. The replay harness restored both fields and verified each input hash before comparing decisions. No production planner, placement weights, lease, or dispatch changes.

Measured responsiveness alone cannot establish that users received useful replies. The live check must still separate no-target errors, admission failures, confirmed empty suggestions and device delivery.
