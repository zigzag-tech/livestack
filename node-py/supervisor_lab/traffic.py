"""Worlds replayed from recorded requests (extract.py) instead of invented ones.

Measured: when each request came, which model, how long most of them ran, memory and load times.
Assumed: how long a request ran where no log says (SECONDS), importance and patience (worlds.CLASS).
Not represented: models spanning two cards, host memory, other hosts a caller might try, reservations."""
from __future__ import annotations

import collections
import gzip
import json
import random
import statistics as st

from .sim import Job, Sim, Spec
from .worlds import CLASS

CLS = dict(asr="speech", asr_first_speaker="speech", align="tts", diarize="tts", voxcpm="tts", qwen="tts",
           embed_embeddinggemma_2="embed", embed_multi="embed")
SECONDS = dict(voxcpm=3.3, qwen=5, diarize=8, align=.5, flux2_klein_4b=3.4, flux_2_dev_depth_int8=70, minimax_h3=60,
               asr=4, asr_first_speaker=5, embed_embeddinggemma_2=.1)
BULK = ("tts", "image")             # a run of these is one caller working through a list


def cls(unit):
    return CLS.get(unit) or ("llm" if unit.startswith(("qwen4", "llm", "inkling", "flash")) else "image")


def load(path, units):
    """Requests of known models, sorted. The node's own log wins over the broker's for the same model."""
    with gzip.open(path, "rt") as f:
        rs = [r for r in map(json.loads, f) if r[1] in units and r[3] != "transport"]
    first = {}
    for t, u, _, _, src in rs:
        if src == "node":
            first.setdefault(u, t)
    return [r for r in rs if r[4] != "broker" or r[0] < first.get(r[1], 1e18)]


def windows(rs, start, end, hours=2.0, least=5):
    """Start times of the stretches with enough going on, and with at least two models in play."""
    n = collections.defaultdict(list)
    for r in rs:
        if start <= r[0] < end:
            n[int((r[0] - start) // (hours * 3600))].append(r[1])
    return [start + k * hours * 3600 for k, us in sorted(n.items()) if len(us) >= least and len(set(us)) > 1]


def make(rs, cards, units, t0, hours=2.0, idle="today", gap=30.0):
    """units: {name: (GB, load seconds, priority, callers at once)}; cards: {name: GB}."""
    end, r = t0 + hours * 3600, random.Random(int(t0))
    mine = [x for x in rs if t0 <= x[0] < end]
    before = collections.defaultdict(list)          # what was known beforehand: how long these ran until now
    for t, u, s, _, _ in rs:
        if t < t0 and s:
            before[u].append(s)
    used = sorted({x[1] for x in mine})
    est = {u: max(.1, st.median(before[u][-200:]) if before[u] else SECONDS.get(u, 5)) for u in used}
    names = {u: f"M{i + 1}" for i, u in enumerate(used)}
    specs = []
    for u in used:
        gb, ld, prio, conc = units[u]
        c = CLASS[cls(u)]
        specs.append(Spec(names[u], cls(u), gb, ld, prio, c[3], max(conc, c[4]), gb, ld))
    s = Sim(specs, {f"C{i + 1}": g for i, g in enumerate(cards.values())}, idle=idle)
    s.end, s.ids_j, s.item_est = hours * 3600, 0, {names[u]: est[u] for u in used}
    s.long = 1.0

    def add(u, t, secs):
        s.ids_j += 1
        c = CLASS[cls(u)]
        s.add(Job(f"J{s.ids_j}", names[u], t - t0, len(secs), est[u], max(.1, st.mean(secs)), c[3],
                  None if len(secs) > 1 else c[6], safe=r.random() < .9))
    run = {}
    for t, u, secs, _, _ in mine:
        secs = secs or est[u]
        if cls(u) not in BULK:
            add(u, t, [secs])
            continue
        b = run.get(u)
        if b and t <= b[1] + gap:
            b[1] = max(b[1], t + secs); b[2].append(secs)
        else:
            if b:
                add(u, b[0], b[2])
            run[u] = [t, t + secs, [secs]]
    for u, b in run.items():
        add(u, b[0], b[2])
    return s
