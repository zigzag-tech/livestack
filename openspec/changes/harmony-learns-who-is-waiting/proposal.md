# Harmony learns who is waiting

## Why

Owner, 2026-12-10: do not write a rule that dictation beats image generation. Harmony
should notice that dictation is asked for very often and needs a short delay, and come to
prioritise it.

The planner already prices an eviction in seconds (`planner._protection`). It knows what a
reload costs. It does not know how likely the unit is to be wanted again, or what a second
of waiting means to the caller. So a 422 s reload always outweighs a person with the mic
open, and a 60 s idle floor is the same for a model used 100 times a day and one used
twice.

Measured on real sessions, 21 days, speech monitor probes removed (540 dictations on
xc-mac-studio):

| Idle window | Cold starts | Loaded but idle |
|---|---|---|
| 60 s (the configured floor) | 61% | 0.3 h/day |
| 10 min (set by hand, 2026-12-10) | 28% | 1.7 h/day |
| learned from the gaps alone | 29% | 1.5 h/day |

The learned window saw only past gaps, and found the hand-set answer. This is a replay, not
what ran: since 2026-12-03 the Mac already adapted its window (44109100), from gaps that
counted the monitor's probes.

## What Changes

- **Demand is remembered per unit**, from real requests: how soon the next one tends to
  come. Health probes and speculative warms do not count. (The speech monitor alone makes
  a request every five minutes; counted, it would teach Harmony that nobody sleeps.)
- **Urgency is learned too**: how long a unit's callers actually allow, from the wait
  budget they send and from when they give up.
- **One cost, used everywhere.** A wait is measured in the caller's own patience: 5 s is
  more than all of a dictation's patience and almost none of a painting's. Keep-warm
  length, eviction, and who yields to whom all compare that cost.
- **Bounded and explainable.** Today's floors, caps and batch rule stay as limits. With
  too little history the behaviour is exactly today's. Every decision says in words what
  it expected.
- **Shadow first.** It logs what it would have done beside what was done, and acts on a
  host only after replay and shadow show fewer people kept waiting.

No unit, kind or class is named anywhere in the policy.
