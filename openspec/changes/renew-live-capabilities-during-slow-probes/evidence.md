# Observer renewal evidence, December 30

## Live symptom

Across 14 bounded reads of the North America observer, a 10.03-second read left 43 fresh peers with pending capability. All three reachable embedding nodes and both language nodes lost readiness together. They recovered on the next read. A separate comparison joined 25 scoped retrieval failures to a request rejected before dispatch for lack of a matching embedding node. Two public router refreshes timed out at 12:46 and 13:32 UTC. These are distinct observations. They do not establish the cause of every missing suggestion.

## Isolated comparison

A 74-peer loopback fleet had 48 measured reachable peers, including three embedding workers. Twelve or 26 missing peers returned HTTP 503 after 4.68 seconds. The same observer and router APIs evaluated both revisions with a 15-second descriptor lifetime. Two runs started the measured peers at ages 8.9 and 12 seconds. Another reader took a view every 720 ms while the original reads remained outstanding. Counts cover all overlapping views during each run.

| Slow peers | Starting age | Prior reads with no embedding option | Revised reads with no embedding option | Prior first result | Revised first result | Revised scan completion |
|---|---|---|---|---|---|---|
| 12 | 8.9 s | 4/13 | 0/15 | 9.37 s | 4.002 s | 10.48 s |
| 12 | 12 s | 0/13 | 0/13 | 9.39 s | 4.003 s | 9.39 s |
| 26 | 8.9 s | 24/33 | 0/33 | 23.42 s | 4.002 s | 23.41 s |
| 26 | 12 s | 12/33 | 0/33 | 23.43 s | 4.007 s | 23.44 s |

The timing comparison preceded the final adjustment to capture registration identity before thread handoff. All revised first results contained three working embedding options. Every overlapping revised view kept all 48 healthy workers. Both versions kept at most six client reads in flight, never duplicated an outstanding read, and issued exactly one request to each overdue missing peer. In the 26-peer runs, renewal under sustained demand raised descriptor reads from 26 and 74 respectively to 170 in each case. For 12 missing peers, the revised totals were 60 and 60, up from 12 and 60. A quiet owner did not generate additional requests for a peer after its first success. The four-second limit applies to the capability phase. Residence and registration checks are independent.

## Tests and compatibility

The new loopback checks failed before the respective changes for a mid-round deadline, a reader arriving late during a quiet interval and the first reader waiting for a blocked round. Tests exercise true expiry, explicit failure, uncached calls, late coordinator failure, replacement, overlap, recovery, and a real routing decision. The Linux run with pinned mesh dependencies passed 601 tests and 13 subtests, including mixed mesh and HTTP peers.

The deployed observer and public router use different packages. The isolated pairing used the installed observer baseline with only the changed module replaced, Python 3.12, its pinned network extension and a separate process for the router at 281c4808. Eight checked routing source digests matched the public deployment. A loopback HTTP server exercised the service under its installed HTTP libraries. The installed test client adapter was incompatible with that HTTP library, so this check used real Uvicorn and HTTPX. All 47 tests passed. A separate service startup over 50 real facades reported 48 ready and two deliberate failures.

The older regional router at d92427af selected an unverified cold worker in three of three controls with either observer. The public router rejected all three and selected the verified cold worker on recovery. The regional pin requires its own guarded rollout. None of these controls measures user acceptance.

## Placement ledger replay

All 5,179 action rows since the current observer started referenced 2,919 unique planner snapshots. Both immutable packages reproduced all 2,919 plans, with zero mismatches, missing snapshots or rows lacking a snapshot. The replay verified each compressed record against its content digest and round-tripped the world and policy. The observer scan never appends to the placement ledger. All 24 current specifications passed ordinary validation and the change passed strict validation.
