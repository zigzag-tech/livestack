"""Stage 1, copy the searching teacher; stage 2, reinforce the model's own better lines.

    python -m supervisor_lab.train sft DATA.jsonl.gz OUT --model LiquidAI/LFM2.5-350M
    python -m supervisor_lab.train rl  DATA.jsonl.gz OUT --model SFT_OUT
Stage 1 draws its target from every line the teacher scored, weighted by saving, so near-ties are
not taught as mistakes. Stage 2 scores each sampled line in imagined futures (never the real one);
the reward is the saving against `none`, squashed; an invalid line gets -1. It raises the expected
reward WITHIN the set of candidate lines. Plain REINFORCE collapsed into gibberish after 400 steps."""
import argparse
import gzip
import json
import math
import os
import random
import time
from multiprocessing import Pool

import torch

from . import commands, teacher
from .dataset import unpack
from .model import batch, load, logp, write
from .vary import vary


def rows(path):
    with gzip.open(path, "rt") as f:
        return [json.loads(l) for l in f]


def told(x, r):
    """This example in other words (vary.py), new each time it is drawn. `back`: an answer in the world's own labels."""
    t, to, back = vary(x["text"], r)
    return dict(x, text=t, best=to(x["best"]), scores={to(l): v for l, v in x["scores"].items()}, back=back)


def target(x, r, temp=20.0):
    ls = [l for l, v in x["scores"].items() if v >= x["scores"].get(x["best"], 0) - 3 * temp]
    top = max(x["scores"][l] for l in ls)
    w = [math.exp((x["scores"][l] - top) / temp) for l in ls]
    return x["best"] if x["best"] == "none" else r.choices(ls, w)[0]


def reward(a):
    state, line, seed = a
    try:
        sim = unpack(state)
        if line == "none":
            return 0.0
        if commands.apply(sim.fork(), line):
            return -1.0
        return math.tanh(teacher.score(sim, [line], 4, 1200, seed)[line][0] / 100)
    except Exception:                               # a line that breaks the world is a bad line
        return -1.0


def keep(path, step, m, opt, r):
    """Everything needed to go on as if never stopped; replaced in one move, so a kill cannot spoil it."""
    torch.save(dict(step=step, model=m.state_dict(), opt=opt.state_dict(), r=r.getstate(), rng=torch.get_rng_state(),
                    cuda=torch.cuda.get_rng_state_all() if torch.cuda.is_available() else []), path + ".part")
    os.replace(path + ".part", path)


def resume(path, m, opt, r):
    """The step to go on from."""
    if not os.path.exists(path):
        return 0
    c = torch.load(path, map_location="cpu", weights_only=False)        # written by keep(), never from elsewhere
    m.load_state_dict(c["model"]); opt.load_state_dict(c["opt"]); r.setstate(c["r"]); torch.set_rng_state(c["rng"])
    if c["cuda"]:
        torch.cuda.set_rng_state_all(c["cuda"])
    return c["step"]


def main():
    p = argparse.ArgumentParser(); p.add_argument("stage", choices=("sft", "rl")); p.add_argument("data"); p.add_argument("out")
    p.add_argument("--model", default="LiquidAI/LFM2.5-350M"); p.add_argument("--steps", type=int, default=1500)
    p.add_argument("--bs", type=int, default=8); p.add_argument("--lr", type=float); p.add_argument("--n", type=int, default=6)
    p.add_argument("--procs", type=int, default=8); p.add_argument("--seed", type=int, default=0)
    p.add_argument("--anchor", type=float, default=.1); p.add_argument("--slice", type=int, default=4)
    p.add_argument("--save-s", type=float, default=120)
    a = p.parse_args(); r = random.Random(a.seed); torch.manual_seed(a.seed)
    data = rows(a.data)
    assert min(x["seed"] for x in data) >= 10_000, "test worlds in the training data"
    tok, m = load(a.model); m.train()
    lr = a.lr or (5e-5 if a.stage == "sft" else 1e-5)
    opt = torch.optim.AdamW(m.parameters(), lr=lr, weight_decay=.01, foreach=False)
    pool = Pool(a.procs) if a.stage == "rl" else None
    ckpt = a.out + ".ckpt"; first = resume(ckpt, m, opt, r); saved = time.time()
    if first:
        print(f"resumed at step {first}", flush=True)
    for step in range(first, a.steps):
        for g in opt.param_groups:
            g["lr"] = lr * min(1, (step + 1) / 50) * (1 - step / a.steps)
        xs = [told(x, r) for x in r.sample(data, min(a.bs, len(data)))]; total = 0.0; say = ""; todo = []
        if a.stage == "sft":
            groups = [[(x["text"], target(x, r))] for x in xs]
        else:
            m.eval(); lines = write(tok, m, [x["text"] for x in xs], True, a.n); m.train()
            groups, known = [], []
            for i, x in enumerate(xs):              # its own lines, beside those the teacher scored
                mine = list(dict.fromkeys(lines[i * a.n:(i + 1) * a.n]))
                known.append({l: math.tanh(v / 100) for l, v in x["scores"].items()} | {"none": 0.0})
                groups.append([(x["text"], l) for l in dict.fromkeys([*mine, *known[-1]])])
            ask = [(i, l) for i, g in enumerate(groups) for _, l in g if l not in known[i]]
            for (i, l), v in zip(ask, pool.map(reward, [(xs[i]["state"], xs[i]["back"](l), a.seed * 10_000 + step) for i, l in ask], 1)):
                known[i][l] = v
            R = [known[i][l] for i in range(len(xs)) for l in lines[i * a.n:(i + 1) * a.n]]
            say = f" reward {sum(R) / len(R):.3f}"
        for i, g in enumerate(groups):
            # Slices of one group share a softmax, so its gradient is taken in two passes: weights, then sums.
            if a.stage == "sft":
                w = [-1.0]
            else:
                with torch.no_grad():
                    lp = torch.cat([logp(m, *batch(tok, g[k:k + 8], m.device)) for k in range(0, len(g), 8)])
                q = lp.softmax(0); v = torch.tensor([known[i][l] for _, l in g], device=q.device)
                w = (-(q * (v - (q * v).sum()))).tolist()   # d/dlogp of -sum(q v): bounded, fades with q
                g = g + [(xs[i]["text"], target(xs[i], r))]
                w.append(-a.anchor)                 # keep copying the teacher a little: stays in the language
            todo += zip(g, w)
        todo.sort(key=lambda t: len(t[0][0]))
        for k in range(0, len(todo), a.slice):
            part = todo[k:k + a.slice]
            loss = (torch.tensor([w for _, w in part], device=m.device)
                    * logp(m, *batch(tok, [g for g, _ in part], m.device))).sum() / len(xs)
            loss.backward(); total += loss.item()
        torch.nn.utils.clip_grad_norm_(m.parameters(), 1.0); opt.step(); opt.zero_grad()
        if step % 20 == 0:
            print(f"step {step} loss {total:.4f}{say}", flush=True)
        if a.stage == "rl" and step % 300 == 299:
            m.save_pretrained(f"{a.out}-{step + 1}"); tok.save_pretrained(f"{a.out}-{step + 1}")
        if time.time() - saved > a.save_s:          # it may be stopped at any moment (give_way.py)
            keep(ckpt, step + 1, m, opt, r); saved = time.time()
    m.save_pretrained(a.out); tok.save_pretrained(a.out)
    if os.path.exists(ckpt):
        os.remove(ckpt)


if __name__ == "__main__":
    main()
