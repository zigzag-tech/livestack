# Design

## Three cheap checks, each for what it is good at

| Question | Tool | Cost |
|---|---|---|
| Can a rule ever do something forbidden, in any order of events? | TLA+ (`model/`) | seconds |
| Is it faster, and by how much, under our real load? | replay (`evidence/sim.py`), then the policy lab | about a minute, no GPU |
| Does the engine behave as the model assumes? | probe (`evidence/probe*.py`) | a few short calls |

TLA+ cannot say what is faster; a replay cannot show that a bad case never happens. The first replay predicted 97%
reuse because its cache was idealised; only the probe showed the 132-token cliff. All three are needed.

## What the model checked (`model/PrefixAffinity.tla`)

2 servers, 2 handles, 4 requests, queues to 3, stale view, crashes: every reachable state.

| Variant | Result |
|---|---|
| `cost` (this design) | all rules hold |
| `sticky` | breaks BoundedWait; `sticky_dead`: also refuses a request while another server is up |
| `no_local_count` | a stale view piles requests on one server: the router must count what it sent since the last view |
| `all_kinds` | a cache hint moves speech off the shortest queue |

Rules: a request never waits behind more work than the cache saves; only LLM requests are moved by a cache; a dead or
wrong hint costs a retry, never the request; every request is answered or refused. The model has ONE router. Several
routers cannot see one another's sends within a view period, so BoundedWait is per router.

## What the replay showed

6 h of real calls on both servers as background (2026-12-10), 60 Overlord-like conversations on top, 12 seeds.
Seconds per model call:

| Load on zz-leaky | Prompts | Policy | p50 | p95 | p99 |
|---|---|---|---|---|---|
| today | as they are | today | 2.99 | 2.99 | 2.99 |
| today | primed | today | 1.32 | 1.32 | 2.90 |
| x4 | primed | today | 1.32 | 4.00 | 8.19 |
| x4 | primed | cost | 1.32 | 3.60 | 8.27 |
| x6 | primed | today | 1.32 | 5.02 | 8.25 |
| x6 | primed | sticky | 1.32 | 60.49 | 261.04 |
| x6 | primed | cost | 1.32 | 4.75 | 8.29 |

**Priming is most of the gain; cache-aware placement adds a little at p95 under load; stickiness is harmful.** So
priming goes first, and the ranker must earn its place in shadow.

Limits: background calls stay where they really ran and their wait is not replayed; load x4/x6 is the same trace shifted;
the conversations are synthetic; the cache is 27 whole prompts (8 GiB at the ~300 MiB seen per entry); the cost of a
priming call is left out. Real handles in the demand log (task 1.2) replace the synthetic part.
