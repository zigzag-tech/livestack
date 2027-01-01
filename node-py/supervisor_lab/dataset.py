"""Make training examples: what the supervisor would read, and what each candidate line would save.

    python -m supervisor_lab.dataset OUT.jsonl.gz --worlds 400 --procs 12
Visits come at a rhythm that differs from world to world (trial.visits, "varied"). One visit in four applies a random valid line instead
of the best, so the examples include the messes a mediocre supervisor makes. With --model, the model
drives and the teacher only marks: examples from the situations the model gets itself into. `state` is the pickled
world, for scoring the model's own lines later (rl.py); load only files this script wrote."""
import argparse
import base64
import gzip
import json
import pickle
import random
from multiprocessing import get_context

from . import commands, teacher, traffic, trial
from .observe import text

TRAIN_FROM = 100_000                                # below 10,000 is reserved for testing


def unpack(state):
    return pickle.loads(gzip.decompress(base64.b64decode(state)))


def example(s, last, seed, r, said=None):
    """(the teacher's line, the example or None). `said`: the model's line, marked along with the rest."""
    best, sc = teacher.choose(s, 5, 1200, int(s.now) + 1, first=1, keep=6, also=said)
    if best == "none" and said in (None, "none") and r.random() >= .35:
        return best, None                           # `none` dominates; keep about a third of it
    ok = {l: round(m, 1) for l, (m, _e) in sc.items() if m > -1e5}
    top = dict(sorted(ok.items(), key=lambda x: -x[1])[:8]); top["none"] = 0.0
    if said in ok:
        top[said] = ok[said]
    x = dict(seed=seed, t=round(s.now), text=text(s, last), best=best, scores=top,
             state=base64.b64encode(gzip.compress(pickle.dumps(s))).decode())
    return best, x if said is None else dict(x, said=said)


def worth(r):
    """Is there anything to learn in this world? Not if nobody waits, nor if most are turned away whatever one does."""
    return r["cost"] > 5 and r["n_refused"] < .25 * r["n_jobs"]


def one(world):
    seed = getattr(world, "seed", world)
    out, r = [], random.Random(seed + 9)
    idle = "today" if world is not seed else r.choice(("today", "breakeven"))     # recorded traffic: today's rule

    if not worth(trial.run(world, idle=idle)):
        return []

    def decide(s, last):
        best, x = example(s, last, seed, r)
        if x:
            out.append(x)
        return r.choice(commands.options(s)) if r.random() < .25 else best

    trial.run(world, decide, "varied", idle=idle)
    return out


def mark(a):
    state, last, seed, said = a
    s = pickle.loads(state)
    return example(s, last, seed, random.Random(f"{seed} {s.now}"), said)[1]


def driven(name, seeds, pool):
    """The model drives these worlds side by side, half of them under each idle rule."""
    from .model import load, write
    tok, m = load(name); m.eval()
    for idle, ws in (("today", seeds[::2]), ("breakeven", seeds[1::2])):
        out = []

        def decide(vs):
            ls = [l for k in range(0, len(vs), 32) for l in write(tok, m, [text(s, last) for s, last in vs[k:k + 32]])]
            out.extend(pool.map(mark, [(pickle.dumps(s), last, s.seed, l) for (s, last), l in zip(vs, ls)], 1))
            return ls
        trial.run_many(ws, decide, "varied", idle=idle)
        yield [x for x in out if x]


if __name__ == "__main__":
    p = argparse.ArgumentParser(); p.add_argument("out"); p.add_argument("--worlds", type=int, default=400)
    p.add_argument("--start", type=int, default=TRAIN_FROM); p.add_argument("--procs", type=int, default=12)
    p.add_argument("--model", help="let this model drive")
    p.add_argument("--traffic", help="file of recorded stretches: worlds are mixed from these")
    p.add_argument("--near", help="file of failures (regrind `similar`): worlds are cousins of these")
    a = p.parse_args()
    assert a.start >= 10_000, "worlds below 10,000 are the test set"
    ws = range(a.start, a.start + a.worlds)
    if a.traffic:
        traffic.Mix.read(a.traffic); ws = [traffic.Mix(i) for i in ws]
    if a.near:
        with gzip.open(a.near, "rt") as f:
            traffic.Near.cases = json.load(f)
        ws = [traffic.Near(i) for i in range(a.start, a.start + a.worlds)]
    with get_context("fork").Pool(a.procs) as pool, gzip.open(a.out, "wt") as f:
        for rows in driven(a.model, ws, pool) if a.model else pool.imap_unordered(one, ws):
            for x in rows:
                f.write(json.dumps(x) + "\n")
            f.flush()
