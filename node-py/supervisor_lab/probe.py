"""Where does the model go wrong? Single decisions, each scored in many fresh futures.

    python -m supervisor_lab.probe MODEL VAL.jsonl.gz [--out CASES.jsonl]
Much less noisy than the exam, so it is the test to use between training steps. VAL must come from
worlds the model was not trained on (300,000 and up by convention)."""
import argparse
import collections
import json
import random
import statistics as st
from multiprocessing import Pool

from . import commands, teacher
from .dataset import unpack
from .train import rows
from .vary import vary


def value(a):
    state, lines, futures = a
    sim = unpack(state)
    ok = [l for l in set(lines) if l != "none" and not commands.apply(sim.fork(), l)]
    sc = {l: v[0] for l, v in teacher.score(sim, ok, futures, 1200, 4242).items()} if ok else {}
    return [0.0 if l == "none" else sc.get(l) for l in lines]


def main():
    p = argparse.ArgumentParser(); p.add_argument("model"); p.add_argument("data"); p.add_argument("--out")
    p.add_argument("--futures", type=int, default=16); p.add_argument("--procs", type=int, default=16)
    p.add_argument("--plain", action="store_true", help="labels and order as generated")
    a = p.parse_args()
    from .model import load, write
    data = rows(a.data); r = random.Random(7); back = [str] * len(data)
    if not a.plain:                                 # labels, order and wording it cannot have learned by heart
        new = [vary(x["text"], r) for x in data]; back = [b for _, _, b in new]
        for x, (t, _, _) in zip(data, new):
            x["text"] = t
    tok, m = load(a.model); m.eval(); said = []
    for i in range(0, len(data), 64):
        said += write(tok, m, [x["text"] for x in data[i:i + 64]])
    said = [b(l) for b, l in zip(back, said)]
    with Pool(a.procs) as pool:
        v = pool.map(value, [(x["state"], [l, x["best"]], a.futures) for x, l in zip(data, said)], chunksize=4)
    by = collections.defaultdict(list)
    for x, l, (mine, best) in zip(data, said, v):
        x.update(said=l, said_value=mine, best_value=best); del x["state"]
        mine = mine or 0.0
        by["all"].append((mine, best)); by["teacher " + x["best"].split()[0]].append((mine, best))
        by["model " + (l.split() or ["empty"])[0]].append((mine, best))
    for k, c in sorted(by.items(), key=lambda kv: -len(kv[1])):
        print(f"{k:18s} n {len(c):5d}  model {st.mean(x for x, _ in c):7.1f}  teacher {st.mean(y for _, y in c):7.1f}")
    print(json.dumps(dict(model=a.model, n=len(data), invalid=sum(x["said_value"] is None for x in data),
                          harmful=sum((x["said_value"] or 0) < -20 for x in data),
                          captured=round(sum(x for x, _ in by["all"]) / sum(y for _, y in by["all"]), 3))))
    if a.out:
        with open(a.out, "w") as f:
            for x in data:
                f.write(json.dumps(x) + "\n")


if __name__ == "__main__":
    main()
