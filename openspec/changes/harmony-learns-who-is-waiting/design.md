# Design

## The cost

For resident V and a request R that wants its room, over the time R would hold it (H):

    evict V if  wait(R) / patience(R)  >  P(V wanted within H) x coldwait(V) / patience(V)

- `wait(R)`: how long R waits if V stays (its protection, or its expected idle end).
- `P(V wanted within H)`: from V's recent gaps between real requests, given how long it
  has already been idle.
- `coldwait(V)`: what V's next caller then pays: V's measured load, plus whatever of R's
  own protection is left. This second part is what is missing today. Evicting speech looks
  free because it reloads in seconds; it is not free if the newcomer then holds the card
  for seven minutes.
- `patience`: the unit's learned wait budget.

Keep-warm is the same question without an R: hold while the expected saving to the next
caller exceeds the price of idle memory. That price is the one number a person sets. It
is fleet-wide, not per model.

## The same cost between machines (2026-12-20)

The router asks the same question one level up, over ways to serve a request instead of
units to evict. Every way gets one price, in seconds, and the cheapest wins:

    cost = urgency x (round trips + expected load) + harm to whoever is displaced

- **Expected load** of a unit the view calls loaded is not zero: it is its cold start times
  the chance that it unloaded since the view was read.
- **Harm** is `P(wanted again) x urgency x cheapest way back`. The way back is fleet-wide:
  a displaced unit that is also loaded elsewhere costs little. That gives most of what
  moving a unit between machines would, without moving one.

Distance before warmth, free room before an eviction, and "speech does not cross an ocean"
are then results of the price, not separate rules.

`placement_cost.py` (`waiting-cost@1`) is the first half: a `placement/v1` ranker run in
shadow, with every term measured or the candidate left unpriced. It takes the displaced
unit as certainly wanted again (no estimator yet, task 2) and does not look for a copy
elsewhere. `python -m livestack_node.placement_cost <log>` replays it.

Replay over 7,078 logged speech decisions of 2026-12-20, cold starts supplied by hand
(1.8, 19.7 and 35 s): after that day's two routing changes it agreed with every decision
it could price; before them it would have moved 101, each to spare an ocean crossing to
a unit likely to have unloaded.

**A third way out: shrink.** Some units hold memory only for speed (a model with layers
offloaded to RAM). Making one smaller costs a little speed for good instead of a reload
now. The case that started this was 0.4 GB short beside a model that fills whatever
card it is given. A unit could declare the least it needs and what it loses there, and the
price would compare the three. Not built: one static setting fixed that case.

## What is learned, from what

| Quantity | Source | Until enough is seen |
|---|---|---|
| gap distribution | start and end of real requests, decayed over days | today's floors |
| patience | `wait_budget_s`, shortened by observed give-ups | the request's own budget |
| load time, footprint | already measured | as today |

Adaptive keep-warm (`process_node.observed_return_s`) already learns from gaps on the
node. It moves to the same estimator, so node and broker cannot disagree, and it stops
counting probes.

**Not learned: whether a caller may be believed.** Patience is an opening for a caller to
claim urgency. A unit whose callers say 1 s and then wait 60 s is given 60 s.

## Limits that stay

`min_residency_s`, an arriving load, a queued batch, `batch_window_s` as the longest any
request is held off, and hard pins. Frequent demand can therefore delay a rare request,
never starve it.

## Bounds

Per unit: at most 200 recent gaps and 200 waits, on disk beside the load times, dropped
after 30 days without use.

## Why not a priority number

A number is right until usage changes and nobody edits it. It also cannot say "dictation
at 10:00, paintings at 03:00", which the gaps say by themselves.

## Risks

- **Probes and retries look like demand.** Requests carry a purpose; unknown callers count
  once per burst.
- **A quiet weekend makes speech look rare.** The first dictation after a long gap is cold,
  as today. Time-of-day is a later step, only if replay shows it pays.
- **The decision log lacks the wait budget.** It must be recorded before urgency can be
  replayed; until then only the keep-warm half is proven on history.
