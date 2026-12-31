"""Make training examples: what the supervisor would read, and what each candidate line would save.

    python -m supervisor_lab.dataset OUT.jsonl.gz --worlds 400 --procs 12
Visits come at random gaps (10 s to 30 min). One visit in four applies a random valid line instead
of the best, so the examples include the messes a mediocre supervisor makes. `state` is the pickled
world, for scoring the model's own lines later (rl.py); load only files this script wrote."""
import argparse
import base64
import gzip
import json
import pickle
import random
from multiprocessing import Pool

from . import commands, teacher, trial, worlds

TRAIN_FROM = 100_000                                # below 10,000 is reserved for testing


def one(seed):
    out, r = [], random.Random(seed + 9)

    def decide(s, last):
        best, sc = teacher.choose(s, 5, 1200, int(s.now) + 1, first=1, keep=6)
        if best != "none" or r.random() < .35:      # `none` dominates; keep about a third of it
            ok = {l: round(m, 1) for l, (m, _e) in sc.items() if m > -1e5}
            top = dict(sorted(ok.items(), key=lambda x: -x[1])[:8]); top["none"] = 0.0
            from .observe import text
            out.append(dict(seed=seed, t=round(s.now), text=text(s, last), best=best, scores=top,
                            state=base64.b64encode(gzip.compress(pickle.dumps(s))).decode()))
        return r.choice(commands.options(s)) if r.random() < .25 else best

    trial.run(seed, decide, "random", idle=r.choice(("today", "breakeven")))
    return out


if __name__ == "__main__":
    p = argparse.ArgumentParser(); p.add_argument("out"); p.add_argument("--worlds", type=int, default=400)
    p.add_argument("--start", type=int, default=TRAIN_FROM); p.add_argument("--procs", type=int, default=12)
    a = p.parse_args()
    assert a.start >= 10_000, "worlds below 10,000 are the test set"
    with Pool(a.procs) as pool, gzip.open(a.out, "wt") as f:
        for rows in pool.imap_unordered(one, range(a.start, a.start + a.worlds)):
            for x in rows:
                f.write(json.dumps(x) + "\n")
            f.flush()
