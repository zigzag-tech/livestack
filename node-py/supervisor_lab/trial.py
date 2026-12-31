"""Run one world under one supervisor, at any visit interval."""
from __future__ import annotations

import random

from . import commands, worlds
from .observe import text


def run(seed, decide=None, every=60.0, hours=2.0, record=None, **kw):
    """`every`: seconds, or "random" for gaps from 10 s to 30 min. decide(sim, last_visit) -> line."""
    s, r = worlds.make(seed, hours, **kw), random.Random(seed + 5)
    last, t = None, 0.0
    while decide and t < s.end:
        t += every if every != "random" else 10 * 180 ** r.random()
        s.run(min(t, s.end))
        if s.jobs or s.res:
            obs = text(s, last) if record is not None else None
            line = decide(s, last)
            if record is not None:
                record.append((seed, s.now, obs, line))
            commands.apply(s, line)
        last = t
    s.run(s.end)
    return dict(seed=seed, cost=s.total(), parts=dict(s.cost), **{"n_" + k: v for k, v in s.n.items()})
