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

## What building it changed (2026-12-10)

- **Primed in the request's own slot, not when a slot is idle.** The prime and the request read each token once
  between them, so the first request costs one round trip more, not a second reading. Measured on both servers with a
  2,000-word stable part and a 400-word tail that differs every time (tokens reused of ~2,540): unprimed 0, right after
  the prime 1,977 (zz-leaky) and 1,987 (zz-whitby), and the same for the next two requests. No idle-slot scheduler.
- **The handle is the hash of the text**, computed by the node. A caller-chosen name could name the wrong prompt; this
  cannot. The caller says only where the stable part ends.
- **Forgotten on evidence.** The engine says what it reused (`timings.cache_n`). Under half of the primed part means the
  text was evicted, so the next request primes again. A prime that did not help its own request is not paid for again
  for 10 minutes.
- **An engine says whether it needs this** (`Engine.primes_prefix`): llama.cpp does, vLLM reuses by block and does not.

Live on zz-leaky and zz-whitby since 2026-12-10 (release `39f3ce08`). ~1,900-token prompts, the first ~1,460 stable and
a different tail each time, seconds per request: zz-whitby 0.6 marked, 2.0-3.5 unmarked; zz-leaky 1.2-1.8 marked,
1.7-3.1 unmarked. With the Overlord's short test prompts (~750-1,200 tokens) the rules are ~600 of them, so the gain
there is a few tenths of a second on zz-leaky: what is marked has to be long to matter.

## The wait was the router's own burst (2026-12-11)

The ~6 s an owner's message waited (proposal.md, routing 3) looked like a case for reserving a slot. The first 14 h of
demand logs after priming say otherwise (from 2026-12-10 11:30 UTC, calls through zz-overlord's router):

- **The cache is hardly ever on the wrong server.** 91 marked requests, 84 reused their prefix; one went to a server
  without it while the other held it, for 1.1 s of prefill. None of the 91 waited for a slot.
- **Waiting costs far more:** 34 of 463 calls waited over 1 s, 270 s in all. In 28 the other server had a free slot; in
  30 the view did not show the chosen one full, because a load sample is 10.6 s old when used (p95 19.4 s). Of the 66
  calls in their way, 49 came from the same router.

So the router now corrects the view with its own sends and answers since the sample. It is the model's `no_local_count`
rule, and needs no cache, no reservation and no new ranker. Replayed with the real ranker (`evidence/replay_own_sends.py`)
over the 544 calls up to 2026-12-11 01:55 UTC, which include a busy quarter of an hour; seconds, 3 seeds (2 for the last row):

| | wait, total | wait p95 | over 1 s | latency p50 | p95 | p99 |
|---|---|---|---|---|---|---|
| view only | 324-416 | 5.0-5.5 | 50-56 | 6.7-6.9 | 18.6-18.9 | 31.1-34.9 |
| counting its own | 140-182 | 0.9-1.3 | 27-30 | 6.4 | 17.5-18.1 | 25.0-28.1 |
| the same, and a full server's wait priced by its measured service time | 214-243 | 3.2-3.5 | 46-49 | 6.3 | 16.5 | 21.2-21.5 |

With every other caller's load doubled or tripled it is never worse than the view alone.

**What the first rollout taught.** It counted three simultaneous sends onto an already full server but left that server's
wait at the 0.45 s of the sample, so all three joined it and waited 17, 31 and 42 s (2026-12-11 01:53 UTC). Each send
now makes a full server dearer. The second rollout priced a burst that filled a free server as if one call were ahead
of each (seven calls, one server). The trace has no such burst, so no replay showed it: the test now feeds the same calls
to the node's own `UnitQueue` and compares. After a ranking change, send a real burst through the router and read where
it went.

**Next candidate, not shipped: the third row.** A node prices each queued call at its answer's token bound (`max_tokens`,
mostly 4,096), so a server that clears in ten seconds is advertised as a 109 s wait, and is avoided while it sits empty.
Measured service time gives the best tail here. It changes the ranking for every caller, on one trace and few slow
calls, so it goes through shadow (task 3.2).

Limits: the other callers' calls stay where they ran, so above today's load the replay says only "not worse". Other
routers' sends stay unseen until the next sample. Our own sends are priced by token bound on purpose: the node's are,
and the two must be comparable.
