"""How much could a supervisor save? Same worlds, no supervisor against the searching teacher.

    python -m supervisor_lab.headroom OUT.jsonl --worlds 40 --procs 12
Worlds 0-9999 are for testing only; training data starts at 100000."""
import argparse
import json
import os
from multiprocessing import Pool

from . import teacher, trial

ARMS = {"none": (None, "today"), "none, break-even timer": (None, "breakeven"), "300": (300.0, "today"),
        "1800": (1800.0, "today"), "random": ("random", "today"), "300, break-even timer": (300.0, "breakeven"), "1800, break-even timer": (1800.0, "breakeven"),
        "random, break-even timer": ("random", "breakeven")}


def decide(sim, _last):
    return teacher.choose(sim, 5, 1200, int(sim.now) + 1, first=1, keep=5)[0]


def one(a):
    seed, arm = a
    every, idle = ARMS[arm]
    return dict(arm=arm, **trial.run(seed, decide if every else None, every, idle=idle))


if __name__ == "__main__":
    p = argparse.ArgumentParser(); p.add_argument("out"); p.add_argument("--worlds", type=int, default=40)
    p.add_argument("--start", type=int, default=0)
    p.add_argument("--procs", type=int, default=12); a = p.parse_args()
    have = {(r["seed"], r["arm"]) for r in map(json.loads, open(a.out))} if os.path.exists(a.out) else set()
    todo = [(s, k) for s in range(a.start, a.start + a.worlds) for k in ARMS if (s, k) not in have]     # resumes
    with Pool(a.procs) as pool, open(a.out, "a") as f:
        for r in pool.imap_unordered(one, todo):
            f.write(json.dumps(r) + "\n"); f.flush()
