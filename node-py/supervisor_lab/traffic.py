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
from .worlds import CLASS, session, trouble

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
    for u, t, secs in jobs(mine, est, gap):
        add(u, t, secs)
    day = [x for x in rs if t0 - 86400 <= x[0] < t0 and x[1] in names]
    s.past = sorted((t - t0, names[u], len(secs)) for u, t, secs in jobs(day, est, gap))
    return s


def jobs(rs, est, gap):
    """(model, start, [seconds of each item]): a run of close requests for bulk work is one job."""
    out, run = [], {}
    for t, u, secs, _, _ in rs:
        secs = secs or est[u]
        b = run.get(u)
        if cls(u) in BULK and b and t <= b[1] + gap:
            b[1] = max(b[1], t + secs); b[2].append(secs)
            continue
        run[u] = [t, t + secs, [secs]]
        out.append((u, t, run[u][2]))
    return out


T0 = 1_000_000.0


class Mix:
    """Endless new worlds cut from recorded traffic: each model's callers come from a real two-hour stretch,
    but which models meet, on what card, how busy, and what goes wrong is drawn anew.

    sources: {model: [[(seconds into the stretch, seconds it ran or None)], ...]}; units as in `make`."""
    sources, units = {}, {}                         # set once per process, before use

    def __init__(self, seed):
        self.seed = seed

    @classmethod
    def read(cls_, path):
        with gzip.open(path, "rt") as f:
            d = json.load(f)
        cls_.sources, cls_.units = d["sources"], d["units"]

    def __call__(self, idle="today"):
        r, H = random.Random(self.seed), 7200.0
        cards = {c: round(r.uniform(8, 48), 1) for c in "abc"[:r.choice((1, 1, 1, 1, 2, 2, 3))]}
        fit = sorted(u for u in self.sources if self.units[u][0] * 1.4 < max(cards.values()))
        kinds = collections.defaultdict(list)
        for u in fit:
            kinds[cls(u)].append(u)
        big = [u for u in fit if cls(u) in ("llm", "image")]
        mine = {r.choice(big)} if big else set()    # without a large model there is little to decide
        while len(mine) < min(len(fit), r.choice((2, 3, 3, 4, 5))):
            mine.add(r.choice(kinds[r.choice(sorted(kinds))]))
        hit = {x for x in ("memory", "slow_load", "long_items", "foreign", "lease", "shift") if r.random() < .15}
        rs, units = [], {}
        rush = (r.uniform(0, H), r.uniform(300, 2400), r.choice((2, 4))) if r.random() < .3 else None
        for u in sorted(mine):
            gb, ld, prio, conc = self.units[u]
            units[u] = (round(gb * r.uniform(.6, 1.4), 1), round(ld * 3 ** r.uniform(-1, 1), 1), prio,
                        max(1, conc + r.choice((-1, 0, 0, 1))))
            busy = .2 * 20 ** r.random()
            like = r.choice(sorted(self.sources)) if r.random() < .25 else u     # some other model's rhythm
            pace = 2 ** r.uniform(-1, 1)            # the same stretch, denser or thinner
            slow = r.uniform(1.5, 4) if "long_items" in hit and r.random() < .5 else r.uniform(.8, 1.25)
            for k in range(-4, 1):                  # eight hours of history, then the world itself
                b = busy * r.choice((.2, 4)) if k == 0 and "shift" in hit and r.random() < .6 else busy
                for _ in range(max(1, round(b))):
                    src, roll = r.choice(self.sources[like]), r.uniform(0, H)
                    p = min(1.0, b, 800 / len(src))
                    for t, secs in src:
                        at = (t * pace + roll) % H
                        secs = None if like != u else secs and secs * (slow if k == 0 else 1)
                        n = rush[2] if rush and k == 0 and rush[0] < at < sum(rush[:2]) else 1     # all at once
                        for i in range(n if r.random() < p else 0):
                            rs.append([T0 + k * H + min(H - 1, at + i * r.uniform(1, 30)), u, secs, "", ""])
        s = make(sorted(rs, key=lambda x: x[0]), cards, units, T0, idle=idle)
        for sp in s.specs.values():
            sp.true_gb = min(max(cards.values()), sp.gb * (r.uniform(1.1, 1.6) if "memory" in hit and r.random() < .5
                                                            else r.uniform(.85, 1)))
            sp.true_load_s = sp.load_s * (r.uniform(1.5, 4) if "slow_load" in hit and r.random() < .5
                                          else r.uniform(.8, 1.25))
            sp.grow_s = r.choice((0, 60, 600))
            if sp.cls == "speech" and r.random() < .4:
                t = r.uniform(0, H)
                session(s, r, sp.kind, t, min(H, t + r.expovariate(1 / 600)), 1)
        hurry = {k: 3 ** r.uniform(-1, 1) for k in s.specs}        # how soon this model's callers give up
        for _, _, what, j in s.q:
            if what == "arrive" and j.patience:
                j.patience = round(max(8.0, j.patience * hurry[j.kind]))
        trouble(s, r, hit)
        return s


class Near:
    """Cousins of one recorded stretch, usually one where a supervisor did harm: the same models and card,
    with callers, sizes, loads and timing moved a little. `cases`: [[cards, units, requests, t0], ...], the worst first."""
    cases = []                                      # set once per process, before use

    def __init__(self, seed):
        self.seed = seed

    def __call__(self, idle="today"):
        r = random.Random(self.seed)
        rank = [1 / (i + 3) for i in range(len(self.cases))]           # the worst more often, the rest too
        cards, units, rs, t0 = r.choices(self.cases, rank)[0]
        cards = {c: round(g * r.uniform(.9, 1.15), 1) for c, g in cards.items()}
        top = max(cards.values())
        units = {u: (round(min(top - .1, g * r.uniform(.85, 1.15)), 1), l * r.uniform(.6, 1.6), p, c)
                 for u, (g, l, p, c) in units.items()}
        move = {u: (r.uniform(-900, 900), 2 ** r.uniform(-1, 1)) for u in units}        # later or earlier, busier or not
        out = []
        for t, u, secs, a, b in rs:
            d, busy = move[u] if t >= t0 else (0, 1)    # its history stays as it was
            if t >= t0:                             # round and round the two hours, never into the past
                t = t0 + (t - t0 + d + r.uniform(-20, 20)) % 7200
            for _ in range(int(busy) + (r.random() < busy % 1)):
                out.append([t, u, secs and secs * r.uniform(.8, 1.25), a, b])
        return make(sorted(out, key=lambda x: x[0]), cards, units, t0, idle=idle)


def sources(rs, starts, hours=2.0):
    """Cut each model's requests out of these stretches, for Mix."""
    out = collections.defaultdict(list)
    for a in starts:
        g = collections.defaultdict(list)
        for t, u, secs, _, _ in rs:
            if a <= t < a + hours * 3600:
                g[u].append((t - a, secs))
        for u, v in g.items():
            out[u].append(v)
    return out
