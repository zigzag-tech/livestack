"""Run one world under one supervisor, at any visit interval."""
from __future__ import annotations

import random

from . import commands, worlds


def visits(seed, every=60.0, hours=2.0, **kw):
    """Generator: yields (world, last visit) at each visit and takes the answer; returns the result.

    `seed`: a number, or an object that builds a world when called and has its own .seed.
    `every`: seconds, "random" for gaps from 10 s to 30 min, "varied" for a
    rhythm of its own in every world (steady or erratic, busy or rare) with absences of up to an hour, or
    None for never. Train and judge on "varied": a fixed interval teaches a habit, not judgement."""
    if callable(seed):
        s, r = seed(**kw), random.Random(seed.seed + 5)
    else:
        s, r = worlds.make(seed, hours, **kw), random.Random(seed + 5)
    s.seed = getattr(seed, "seed", seed)            # for labelling examples; nothing else may read it
    last, t = None, 0.0
    lo, hi = sorted(10 * 180 ** r.random() for _ in "ab") if every == "varied" else (10.0, 1800.0)
    while every and t < s.end:
        if every == "varied" and r.random() < .05:
            t += r.uniform(600, 3600)               # nobody there for a while
        else:
            t += lo * (hi / lo) ** r.random() if every in ("random", "varied") else every
        s.run(min(t, s.end))
        if s.jobs or s.res:                         # otherwise there is nothing to decide
            commands.apply(s, (yield s, last))
        last = t
    s.run(s.end)
    return dict(seed=s.seed, cost=s.total(), parts=dict(s.cost), **{"n_" + k: v for k, v in s.n.items()})


def run_many(seeds, decide=None, every=60.0, **kw):
    """All worlds side by side; decide(list of (world, last visit)) -> list of lines. In seed order."""
    out, live = {}, {}

    def step(seed, g, line):
        try:
            live[seed] = (g, g.send(line))
        except StopIteration as e:
            live.pop(seed, None)
            out[seed] = e.value
    for s in seeds:
        step(s, visits(s, every if decide else None, **kw), None)
    while live:
        now = list(live.items())
        for (seed, (g, _)), line in zip(now, decide([v for _, (_, v) in now])):
            step(seed, g, line)
    return [out[s] for s in seeds]


def run(seed, decide=None, every=60.0, **kw):
    return run_many([seed], decide and (lambda vs: [decide(*vs[0])]), every, **kw)[0]
