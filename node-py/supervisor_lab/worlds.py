"""Random worlds with surprises. All ranges are assumptions unless a comment says measured.

A world is mostly normal: a supervisor trained only on disasters would never sit still.
Sizes, load times and priorities span what the fleet reported on 2026-12-31 (units of five
hosts); traffic shapes and surprise rates are guesses to be replaced by measured ones."""
from __future__ import annotations

import bisect
import random

from .sim import Job, Sim, Spec

# class: GB range, load seconds, priority, weight, concurrent callers, item seconds, patience
CLASS = {
    "speech": ((4.5, 8.0), (2, 45), 10, 1.0, 4, (2, 10), 20.0),
    "tts": ((5.0, 9.0), (4, 80), 20, .1, 1, (4, 12), None),
    "image": ((5.0, 23.0), (8, 120), 30, .1, 1, (5, 90), None),
    "llm": ((9.0, 23.0), (8, 45), 110, .3, 2, (3, 20), 60.0),
    "embed": ((1.2, 3.3), (2, 10), 130, .3, 4, (.2, 1), 30.0),
}
SURPRISES = ("memory", "slow_load", "long_items", "foreign", "lease", "shift")


def make(seed: int, hours: float = 2.0, surprises=SURPRISES, learn=True, idle="today") -> Sim:
    r = random.Random(seed)
    cards = {f"C{i + 1}": r.choice((8.3, 16.0, 23.8, 23.8, 32.0)) for i in range(r.choice((1, 1, 2)))}
    big, specs = max(cards.values()), []
    kinds = ["speech"] + r.sample(["tts", "image", "image", "llm", "llm", "embed"], r.randint(2, 4))
    hit = {s for s in surprises if r.random() < .18}
    for i, cls in enumerate(kinds):
        (lo, hi), ld, prio, w, conc, _, _ = CLASS[cls]
        gb = round(r.uniform(lo, min(hi, big - .5)) if lo < big - .5 else big - .5, 1)
        load = round(r.uniform(*ld), 1)
        true = gb * r.uniform(.85, 1.0)
        if "memory" in hit and r.random() < .5:
            true = gb * r.uniform(1.1, 1.6)
        specs.append(Spec(f"M{i + 1}", cls, gb, load, prio, w, conc, min(true, big),
                          load * (r.uniform(1.5, 4) if "slow_load" in hit and r.random() < .5
                                  else r.uniform(.8, 1.25)), r.choice((0, 60, 600))))
    s = Sim(specs, cards, learn=learn, idle=idle)
    s.end = hours * 3600
    s.ids_j = 0
    s.item_est = {p.kind: round(r.uniform(*CLASS[p.cls][5]), 1) for p in specs}
    s.long = 3.0 if "long_items" in hit else 1.0
    arrive(s, r, 0.0, s.end, {p.kind: r.uniform(.3, 1.6) for p in specs},
           shift=r.uniform(.2, .8) * s.end if "shift" in hit else None)
    trouble(s, r, hit)
    if r.random() < .2:                             # someone says what is coming
        t = r.uniform(.2, .8) * s.end
        say(s, max(0, t - r.uniform(120, 1200)), r.choice(("demo", "a live meeting", "interviews")) +
            ", keep speech fast", "speech", r.uniform(600, 1800), t)
        session(s, r, next(p.kind for p in specs if p.cls == "speech"), t, t + 1200, 1.0)
    return s


def trouble(s, r, hit):
    """Another program takes memory; someone reserves a card."""
    cards = s.cards
    if "foreign" in hit:
        t, c = r.uniform(.1, .7) * s.end, r.choice(list(cards))
        s.push(t, "foreign", (c, r.uniform(.1, .5) * cards[c]))
        s.push(t + r.uniform(300, 3600), "foreign", (c, 0.0))
    if "lease" in hit:
        t, c, d = r.uniform(.2, .8) * s.end, r.choice(list(cards)), r.uniform(300, 1800)
        s.push(t, "lease", (c, t + d))
        if r.random() < .7:
            say(s, max(0, t - r.uniform(300, 1200)), f"{c} is reserved for other work", "lease", (c, t + d), t)


def say(s, at, text, what, arg, when):
    s.push(at, "note", (text, what, arg, when))


def _job(s, r, kind, t, items):
    cls = s.specs[kind].cls
    est = s.item_est[kind]
    s.ids_j += 1
    s.add(Job(f"J{s.ids_j}", kind, t, items, est, est * s.long * r.lognormvariate(0, .25),
              CLASS[cls][3], None if items > 1 else CLASS[cls][6], safe=r.random() < .9))


def session(s, r, kind, t, end, scale):
    """One person using speech: utterances close together, with pauses."""
    while t < end:
        _job(s, r, kind, t, 1)
        t += r.expovariate(1 / 12) if r.random() < .75 else r.expovariate(1 / 90)


def arrive(s, r, t0, t1, busy, shift=None):
    """Callers between t0 and t1. `busy` scales each model's traffic; `shift` reshuffles it once."""
    for k, spec in s.specs.items():
        f = busy[k]
        cuts = [(t0, shift or t1, f)] + ([(shift, t1, r.uniform(.1, 3))] if shift else [])
        for a, b, f in cuts:
            if spec.cls == "speech":
                t = a + r.expovariate(f / 3600)
                while t < b:
                    d = r.expovariate(1 / 420)
                    session(s, r, k, t, min(b, t + d), f)
                    t += d + r.expovariate(f / 3600)
            elif spec.cls in ("image", "tts") or (spec.cls == "llm" and k[-1] in "13"):
                t = a + r.expovariate(f / 5400)
                while t < b:                        # bulk: total work from a minute to about an hour
                    _job(s, r, k, t, max(1, int(min(3600, r.lognormvariate(5.7, 1.1)) / s.item_est[k])))
                    t += r.expovariate(f / 5400)
            else:
                t = a + r.expovariate(f / 240)
                while t < b:
                    for _ in range(1 + int(r.expovariate(.7))):
                        _job(s, r, k, t, 1)
                    t += r.expovariate(f / 240)


def imagine(s: Sim, seed: int, ahead: float) -> Sim:
    """A possible future that agrees with everything OBSERVED so far.

    The fork's hidden truths and its real future are thrown away and drawn again, so a teacher
    that searches over these never profits from knowing what only the simulator knows."""
    r, f = random.Random(seed), s.fork()
    f.retry_s = 30.0                                # coarser than the world it imagines, and faster
    keep = [e for e in f.q if e[2] in ("plan", "impatient", "idle")]
    now = f.now
    for sp in f.specs.values():
        seen = [x for x in f.res.values() if x.spec.kind == sp.kind]
        g = f.known_gb[sp.kind]
        for x in seen:
            g = max(g, x.gb(now)) if not x.loading else g
        growing = any(not x.loading and x.gb(now) > sp.gb * 1.02 for x in seen)
        sp.true_gb = g * (r.uniform(1, 1.3) if growing else r.uniform(.9, 1.0))
        sp.grow_s = 0.0 if not growing else 300.0
        sp.true_load_s = f.known_load[sp.kind] * r.uniform(.8, 1.4)
    for x in f.res.values():
        x.spec = f.specs[x.spec.kind]
        if x.loading:                               # late already: it finishes some time from now
            x.ready_at = max(x.at + x.spec.true_load_s, now + r.uniform(1, 15))
            keep.append((x.ready_at, f.tick(), "ready", ((x.spec.kind, x.dev), x.gen)))
        elif growing_from(x, now):
            x.ready_at = now - 1
    for j in f.jobs.values():
        pace = getattr(s, "pace", {}).get(j.kind, 1.0)
        t = j.est_s * pace * r.lognormvariate(0, .3)
        if j.state == "running":
            t = max(t, (now - j.start) + r.uniform(.05, .6) * max(j.est_s, now - j.start))
            keep.append((j.start + t, f.tick(), "done", (j.id, j.gen)))
        j.true_s = t
    for e in s.q:                                   # publicly known: the end of a reservation
        if e[2] == "foreign" and e[3][1] == 0.0:
            keep.append((now + r.expovariate(1 / 1200), f.tick(), "foreign", e[3]))
    if any(v == 0 for v in f.foreign.values()):     # nothing is taken now: do not leak a future one
        keep = [e for e in keep if e[2] != "foreign" or f.foreign[e[3][0]] > 0]
    for (_, _, what, arg, when) in f.notes:
        if when > now and what == "lease":
            keep.append((when, f.tick(), "lease", arg))
    f.q = keep
    import heapq
    heapq.heapify(f.q)
    f.long = 1.0
    ids, f.ids_j = f.ids_j, 100000
    if f.past is not None:
        replay(f, r, ahead)
    for k, sp in f.specs.items() if f.past is None else ():
        recent = [t for t, c in f.arrivals if c == k and t > now - 1800]
        if sp.cls == "speech":
            last = max((t for t in recent), default=None)
            if last is not None and now - last < 240 and r.random() < .75 * (1 - (now - last) / 300):
                session(f, r, k, now + r.expovariate(1 / 15), now + r.expovariate(1 / 420), 1)
            for (_, _, what, arg, when) in f.notes:
                if what == "speech" and when + arg > now:
                    session(f, r, k, max(when, now + 5), min(when + arg, now + ahead), 1)
            t = now + r.expovariate(1 / 3600)
            if t < now + ahead:
                session(f, r, k, t, t + r.expovariate(1 / 420), 1)
        else:
            per = (len(recent) + .5) / max(900.0, min(1800.0, now + 300))
            t = now + r.expovariate(per)
            items = [j.items for j in f.jobs.values() if j.kind == k and j.items > 1]
            bulk = bool(items) or sp.cls in ("image", "tts")
            while t < now + ahead:
                _job(f, r, k, t, max(1, int(min(3600, r.lognormvariate(5.7, 1.1)) / f.item_est[k])) if bulk else 1)
                t += r.expovariate(per)
    f.ids_j = ids
    return f


def replay(f, r, ahead, block=300.0):
    """Future callers drawn from the recorded past: five-minute pieces, mostly of the last half hour.

    Keeps real job sizes and bursts, and each model on its own, so unseen combinations appear too."""
    now, by = f.now, {k: [] for k in f.specs}
    for t, k, n in f.past:
        by[k].append((t, n))
    first = min((t for t, _, _ in f.past), default=now)
    for k, seen in by.items():
        ts, t = [t for t, _ in seen], now
        while t < now + ahead:
            lo = now - 1800 if r.random() < .7 else first
            a = r.uniform(max(first, lo), max(first, now - block))
            for u, n in seen[bisect.bisect_left(ts, a):bisect.bisect_left(ts, a + block)]:
                if t + u - a < now + ahead:
                    _job(f, r, k, t + u - a, n)
            t += block
        talks = sum(b - a > 600 for a, b in zip([-1e9] + ts, ts)) + .5      # separate times someone spoke
        t = now + r.expovariate(talks / max(3600.0, now - first))
        if f.specs[k].cls == "speech" and t < now + ahead:      # a quiet half hour is no promise of silence
            session(f, r, k, t, min(now + ahead, t + r.expovariate(1 / 420)), 1)


def growing_from(x, now):
    return x.gb(now) > x.spec.gb * 1.02
