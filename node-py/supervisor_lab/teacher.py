"""Search: try every candidate line in several imagined futures and keep the one that saves most."""
from __future__ import annotations

import math

from . import commands
from .sim import Sim
from .worlds import imagine


def score(sim: Sim, lines, futures=6, ahead=1200.0, seed=0):
    """{line: (mean saving against doing nothing, standard error)}, same futures for every line."""
    rows = {l: [] for l in lines}
    for f in range(futures):
        w = imagine(sim, seed * 1000 + f, ahead)
        base = None
        for l in ["none"] + [l for l in lines if l != "none"]:
            x = w.fork()
            if l != "none" and commands.apply(x, l):
                rows[l].append(-1e6)
                continue
            x.run(sim.now + ahead)
            c = x.total() + .5 * x.n["loads"]       # a nudge against pointless churn
            if l == "none":
                base = c
            if l in rows:
                rows[l].append(base - c)
    out = {}
    for l, v in rows.items():
        m = sum(v) / len(v)
        out[l] = (m, math.sqrt(sum((a - m) ** 2 for a in v) / max(1, len(v) - 1) / len(v)))
    return out


def choose(sim: Sim, futures=6, ahead=1200.0, seed=0, first=2, keep=6, margin=5.0):
    """Two rounds: a quick look at everything, then more futures for the promising few."""
    lines = commands.options(sim)
    if len(lines) == 1:
        return "none", {"none": (0.0, 0.0)}
    a = score(sim, lines, first, ahead, seed)
    top = sorted((l for l in a if l != "none"), key=lambda l: -a[l][0])[:keep]
    b = score(sim, ["none"] + top, futures, ahead, seed + 7)
    best = max(top, key=lambda l: b[l][0] - b[l][1])
    ok = b[best][0] - b[best][1] > margin
    # Only the careful scores: the quick look is one or two futures, and its best lines are mostly lucky.
    return (best if ok else "none"), b


def worth_asking(sim: Sim) -> bool:
    """Nothing waits, nothing runs, nothing is loaded: there is nothing to decide."""
    return bool(sim.jobs or sim.res)
