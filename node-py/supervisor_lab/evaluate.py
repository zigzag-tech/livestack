"""The exam: a trained model as the supervisor in unseen worlds, at several intervals.

    python -m supervisor_lab.evaluate MODEL --worlds 40"""
import argparse
import json
import statistics as st
import time

from . import commands, trial
from .model import load, write
from .observe import text


def main():
    p = argparse.ArgumentParser(); p.add_argument("model"); p.add_argument("--worlds", type=int, default=40)
    p.add_argument("--start", type=int, default=0); p.add_argument("--every", nargs="*", default=["300", "1800", "random"])
    p.add_argument("--idle", nargs="*", default=["today", "breakeven"])
    p.add_argument("--out"); a = p.parse_args()
    assert a.start + a.worlds <= 10_000, "these are training worlds"
    tok, m = load(a.model); m.eval()
    ws = range(a.start, a.start + a.worlds)
    for idle in a.idle:
        base = [x["cost"] for x in trial.run_many(ws, idle=idle)]
        for e in a.every:
            n = dict(lines=0, bad=0, silent=0); took = []

            def decide(vs):
                t = time.time(); ls = [l for k in range(0, len(vs), 32) for l in write(tok, m, [text(s, last) for s, last in vs[k:k + 32]])]; took.append(time.time() - t)
                for (s, _), l in zip(vs, ls):
                    n["lines"] += 1; n["silent"] += l == "none"; n["bad"] += bool(commands.apply(s.fork(), l))
                return ls
            got = [x["cost"] for x in trial.run_many(ws, decide, e if e == "random" else float(e), idle=idle)]
            d = [b - g for b, g in zip(base, got)]
            r = dict(idle=idle, every=e, none=st.mean(base), model=st.mean(got), saved=st.mean(d) / st.mean(base),
                     se=st.stdev(d) / len(d) ** .5 / st.mean(base), better=sum(x > 5 for x in d),
                     worse=sum(x < -5 for x in d), worst=min(d), worlds=len(d), batch_s=st.median(took), **n)
            print(json.dumps(r), flush=True)
            if a.out:
                with open(a.out, "a") as f:
                    f.write(json.dumps(dict(r, model_name=a.model, base=base, costs=got)) + "\n")


if __name__ == "__main__":
    main()
