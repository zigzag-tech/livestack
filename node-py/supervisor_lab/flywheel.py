"""One command per step of the loop in PLAYBOOK.md. Reads hosts' logs; never changes a live host.

    export LAB_DATA=DIR            hosts.json lives there: {host: {ssh, start, cards, units}}
    flywheel.py collect            fetch new requests, give every new two-hour window its side for good
    flywheel.py run ARM            replay all windows under ARM: none, teacher, or a model directory
    flywheel.py report ARM         saving per host; learning and test windows apart
    flywheel.py worst ARM          the learning windows it made worse, and how the teacher did there
    flywheel.py explain ARM HOST T each command there: what the teacher expected, what it really did
    flywheel.py failures ARM OUT   where it lost most against the teacher, as seeds for `dataset --near OUT`
    flywheel.py sources OUT        all learning windows as material for `dataset --traffic OUT`
    flywheel.py gate ARM [OLD]     may this model go further? Judged on test windows only
"""
import collections
import gzip
import json
import os
import random
import re
import subprocess
import sys
import zlib
from multiprocessing import get_context
from pathlib import Path

from . import commands, teacher, traffic, trial
from .observe import text

D = Path(os.environ.get("LAB_DATA", "."))
EVERY = "varied"
HARM = 5.0                          # seconds of waiting: below this a window is called unchanged


class Window:
    def __init__(self, host, t):
        self.host, self.t, self.seed = host, t, zlib.crc32(f"{host} {t:.0f}".encode())
        self.key = f"{host} {t:.0f}"

    def __call__(self, idle="today"):
        h = HOSTS[self.host]
        return traffic.make(ROWS[self.host], h["cards"], h["units"], self.t, idle=idle)


HOSTS, ROWS = {}, {}


def hosts():
    HOSTS.update(json.loads((D / "hosts.json").read_text()))


def read(host):
    p = D / "traffic" / f"{host}.jsonl.gz"
    return traffic.load(p, HOSTS[host]["units"]) if p.exists() else []


def windows(side=None):
    """Every recorded window, or those of one side: "learn" or "test"."""
    hosts(); ROWS.update({h: read(h) for h in HOSTS})
    sides = json.loads((D / "sides.json").read_text())
    return [Window(k.split()[0], float(k.split()[1])) for k, s in sorted(sides.items()) if side in (None, s)]


def collect():
    hosts(); (D / "traffic").mkdir(exist_ok=True)
    src = (Path(__file__).parent / "extract.py").read_text()
    jobs = {h: subprocess.Popen(["ssh", "-o", "ConnectTimeout=20", c["ssh"], f"nice -n 15 python3 - {h}"], text=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE) for h, c in HOSTS.items()}
    for j in jobs.values():
        j.stdin.write(src); j.stdin.close(); j.stdin = None
    p = D / "sides.json"
    sides = json.loads(p.read_text()) if p.exists() else {}
    for h, j in jobs.items():
        new = [l for l in j.stdout.read().splitlines() if l.strip()]
        if j.wait() or not new:
            print(f"{h}: NOT COLLECTED (exit {j.returncode}); keeping what we had"); continue
        f = D / "traffic" / f"{h}.jsonl.gz"         # hosts drop old logs: keep the union
        old = gzip.open(f, "rt").read().splitlines() if f.exists() else []
        rows = sorted({l: 1 for l in old + new}, key=lambda l: json.loads(l)[0])
        tmp = f.with_suffix(".part")
        with gzip.open(tmp, "wt") as g:
            g.write("\n".join(rows) + "\n")
        tmp.replace(f)
        rs = read(h)
        last = rs[-1][0] - 7200 if rs else 0        # an unfinished window waits for the next lap
        ws = [t for t in traffic.windows(rs, HOSTS[h]["start"], HOSTS[h].get("end", 1e18)) if t <= last]
        fresh = [t for t in ws if f"{h} {t:.0f}" not in sides]
        for t in fresh:
            sides[f"{h} {t:.0f}"] = "test" if sum(k.startswith(h + " ") for k in sides) % 3 == 0 else "learn"
        print(f"{h}: {len(rows) - len(old)} new requests, {len(fresh)} new windows, {len(ws)} in all")
    p.write_text(json.dumps(sides, indent=0, sort_keys=True))


def say(s, last):
    return teacher.choose(s, 6, 1200, int(s.now) + 1)[0]


def arm(name):
    return re.sub(r"\W+", "-", Path(name).name)


def results(name):
    p = D / "runs" / f"{arm(name)}.jsonl"
    return {r["key"]: r for r in map(json.loads, p.open())} if p.exists() else {}


def _one(a):
    w, name = a
    return dict(trial.run(w, say if name == "teacher" else None, EVERY), key=w.key)


def run(name):
    (D / "runs").mkdir(exist_ok=True)
    done = results(name); ws = [w for w in windows() if w.key not in done]
    with open(D / "runs" / f"{arm(name)}.jsonl", "a") as f:
        def put(r):
            f.write(json.dumps(r) + "\n"); f.flush()
        if name in ("none", "teacher"):
            ws.sort(key=lambda w: -len(w().q))      # the slow ones first
            with get_context("fork").Pool(max(1, (os.cpu_count() or 2) - 4)) as p:
                for r in p.imap_unordered(_one, [(w, name) for w in ws]):
                    put(r)
        elif ws:
            for w, r in zip(ws, trial.run_many(ws, writer(name), EVERY)):
                put(dict(r, key=w.key))
    print(f"{name}: {len(ws)} windows run, {len(done)} already there")


def writer(name):
    from .model import load, write
    tok, m = load(name); m.eval()

    def decide(vs):
        x = [text(s, l) for s, l in vs]
        o = [None] * len(x); k = sorted(range(len(x)), key=lambda i: len(x[i]))
        for a in range(0, len(k), 16):
            for i, l in zip(k[a:a + 16], write(tok, m, [x[i] for i in k[a:a + 16]])):
                o[i] = l
        return o
    return decide


def compare(pairs, seed=1):
    """pairs: [(cost without, cost with)] -> dict of saving %, its 95% range, windows better and worse."""
    r = random.Random(seed)
    f = lambda k: 100 * (1 - sum(b for _, b in k) / max(1e-9, sum(a for a, _ in k)))
    b = sorted(f(r.choices(pairs, k=len(pairs))) for _ in range(1000))
    return dict(n=len(pairs), saves=f(pairs), lo=b[25], hi=b[975], better=sum(a - c > HARM for a, c in pairs),
                worse=sum(c - a > max(HARM, .02 * a) for a, c in pairs))


def table(name, side, base="none"):
    a, b = results(base), results(name); g = collections.defaultdict(list)
    for w in windows(side):
        if w.key in a and w.key in b:
            g[w.host].append((a[w.key]["cost"], b[w.key]["cost"])); g["all"].append(g[w.host][-1])
    return {h: compare(v) for h, v in g.items()}


def report(name):
    for side in ("learn", "test"):
        print(side)
        for h, c in sorted(table(name, side).items()):
            print("  {:16} {n:4} windows  saves {saves:6.1f}% [{lo:.0f}, {hi:.0f}]  better {better}  worse {worse}".format(h, **c))


def bad(name):
    a, b = results("none"), results(name)
    x = [(b[w.key]["cost"] - a[w.key]["cost"], w) for w in windows("learn") if w.key in a and w.key in b]
    return sorted((x for x in x if x[0] > max(HARM, .02 * a[x[1].key]["cost"])), key=lambda x: -x[0])


def worst(name):
    a, b, t = results("none"), results(name), results("teacher")
    for d, w in bad(name)[:20]:
        x, y = a[w.key], b[w.key]
        print(f"{w.key}: {x['cost']:.0f} -> {y['cost']:.0f}" + (f" (teacher {t[w.key]['cost']:.0f})" if w.key in t else "") +
              "".join(f"  {k} {x['parts'][k]:.0f}->{y['parts'][k]:.0f}" for k in x["parts"] if abs(x["parts"][k] - y["parts"][k]) > 5))


def explain(name, host, t):
    w = Window(host, float(t))
    if w.key not in {x.key for x in windows("learn")}:
        sys.exit("That is not a learning window. Looking inside a test window would spoil the test.")
    decide = None if name == "teacher" else writer(name)
    g = trial.visits(w, EVERY); s, last = next(g)
    print({k: (v.cls, f"{v.gb:.0f}GB", f"loads {v.load_s:.0f}s") for k, v in s.specs.items()}, flush=True)
    try:
        while True:
            line = decide([(s, last)])[0] if decide else None
            best, sc = teacher.choose(s, 6, 1200, int(s.now) + 1, also=line)
            line = line or best
            if line != "none" and not commands.refuse_all(s, line):
                end = []
                for x in ("none", line):
                    q = s.fork(); commands.apply(q, x); q.run(s.now + 3000); end.append(q.cost)
                real = {k: round(end[0][k] - end[1][k]) for k in ("wait", "refused", "redo")}
                print(f"\n== {s.now / 60:.0f}m said {line!r}; teacher says {best!r}; expected {sc.get(line, (0, 0))[0]:+.0f}, "
                      f"really {sum(real.values()):+d} {real}\n{text(s, last)}", flush=True)
            s, last = g.send(line)
    except StopIteration as e:
        print(f"\nEND {e.value['cost']:.0f}")


def gap(name, keep=60):
    """Learning windows by what was lost: harm done, or a saving the teacher found and this model missed."""
    a, b, t = results("none"), results(name), results("teacher")
    x = []
    for w in windows("learn"):
        if w.key in a and w.key in b:
            best = min(a[w.key]["cost"], t.get(w.key, a[w.key])["cost"])
            lost = b[w.key]["cost"] - best
            if lost > max(HARM, .02 * best):
                x.append((lost, w))
    return sorted(x, key=lambda x: -x[0])[:keep]


def failures(name, out):
    cases = []
    for _, w in gap(name):                          # worst first: Near draws the early ones more often
        h = HOSTS[w.host]; rs = [r for r in ROWS[w.host] if w.t - 86400 <= r[0] < w.t + 7200]
        used = {r[1] for r in rs if r[0] >= w.t}
        cases.append([h["cards"], {u: h["units"][u] for u in used}, [r for r in rs if r[1] in used], w.t])
    if not cases:
        sys.exit("No failures: nothing to copy.")
    with gzip.open(out, "wt") as f:
        json.dump(cases, f)
    print(f"{len(cases)} failures in {out}")


def sources(out):
    src, units = collections.defaultdict(list), {}
    by = collections.defaultdict(list)
    for w in windows("learn"):
        by[w.host].append(w.t)
    for h, ts in by.items():
        units.update({u: v for u, v in HOSTS[h]["units"].items() if u not in units})
        for u, v in traffic.sources(ROWS[h], ts).items():
            src[u] += v
    with gzip.open(out, "wt") as f:
        json.dump(dict(sources=src, units=units), f)
    print({u: len(v) for u, v in src.items()})


def verdict(t, old=None):
    """Reasons to hold a candidate back. t, old: table() of it against no supervisor, and against the old model."""
    why = []
    if not t or t["all"]["n"] < 30:
        return ["fewer than 30 test windows"]
    if t["all"]["lo"] <= 0:
        why.append(f"saving not certain: {t['all']['saves']:.1f}% [{t['all']['lo']:.0f}, {t['all']['hi']:.0f}]")
    why += [f"{h} gets worse by {-c['saves']:.1f}%" for h, c in t.items() if c["saves"] < -2]
    if t["all"]["worse"] > .03 * t["all"]["n"]:
        why.append(f"{t['all']['worse']} of {t['all']['n']} windows get worse")
    if old and old["all"]["saves"] <= 0:
        why.append("no better than the model it would replace")
    return why


def gate(name, old=None):
    why = verdict(table(name, "test"), old and table(name, "test", old))
    print("PASS: ask the owner before any live step" if not why else "HOLD: " + "; ".join(why))
    sys.exit(bool(why))


if __name__ == "__main__":
    f = {x.__name__: x for x in (collect, run, report, worst, explain, failures, sources, gate)}.get((sys.argv + [""])[1])
    sys.exit(__doc__) if not f else f(*sys.argv[2:])
