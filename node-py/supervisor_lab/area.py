"""The supervisor as an area of the shared flywheel package (github.com/zigzag-tech/flywheel, cloned at ~/flywheel).

    export FLYWHEEL_DATA=DIR PYTHONPATH=.:$HOME/flywheel
    python -m flywheel supervisor_lab.area:Supervisor COMMAND

DIR holds hosts.json: {host: {ssh, start, cards, units}}. A case is one recorded two-hour window, "HOST START".
Arms: none, teacher, or a model directory. Cost: seconds of a person's waiting (sim.py). Reads hosts' logs; never
changes a live host. Extra command: `sources OUT`, all learning windows as material for `dataset --traffic OUT`."""
import collections
import gzip
import hashlib
import json
import os
import subprocess
import zlib
from multiprocessing import get_context
from pathlib import Path

from flywheel import Area, Limits

from . import commands, teacher, traffic, trial
from .observe import text

EVERY = "varied"
HERE = Path(__file__).parent
HOSTS, ROWS = {}, {}


class Window:
    def __init__(self, host, t):
        self.host, self.t, self.seed = host, t, zlib.crc32(f"{host} {t:.0f}".encode())
        self.key = f"{host} {t:.0f}"

    def __call__(self, idle="today"):
        h = HOSTS[self.host]
        return traffic.make(ROWS[self.host], h["cards"], h["units"], self.t, idle=idle)


def _say(s, last):
    return teacher.choose(s, 6, 1200, int(s.now) + 1)[0]


def _one(a):
    w, arm = a
    return w.key, trial.run(w, _say if arm == "teacher" else None, EVERY)


def _writer(name):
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


class Supervisor(Area):
    best = "teacher"
    limits = Limits(noise=5.0)
    commands = ("sources",)

    def __init__(self, data):
        super().__init__(data)
        HOSTS.update(json.loads((data / "hosts.json").read_text()))

    def version(self):
        h = hashlib.sha256((self.data / "hosts.json").read_bytes())
        for f in ("sim", "commands", "worlds", "traffic", "teacher", "observe", "trial"):
            h.update((HERE / f"{f}.py").read_bytes())
        h.update((HERE.parent / "livestack_node" / "planner.py").read_bytes())
        return h.hexdigest()[:10]

    def _file(self, host):
        return self.data / "traffic" / f"{host}.jsonl.gz"

    def _windows(self, keys):
        ws = [Window(k.split()[0], float(k.split()[1])) for k in keys]
        for h in {w.host for w in ws} - set(ROWS):
            ROWS[h] = traffic.load(self._file(h), HOSTS[h]["units"])
        return ws

    def collect(self):
        (self.data / "traffic").mkdir(exist_ok=True)
        src, out = (HERE / "extract.py").read_text(), {}
        jobs = {h: subprocess.Popen(["ssh", "-o", "ConnectTimeout=20", c["ssh"], f"nice -n 15 python3 - {h}"],
                                    text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) for h, c in HOSTS.items()}
        for j in jobs.values():
            j.stdin.write(src); j.stdin.close(); j.stdin = None
        for h, j in jobs.items():
            new = [l for l in j.stdout.read().splitlines() if l.strip()]
            if j.wait() or not new:
                print(f"{h}: NOT COLLECTED (exit {j.returncode}); keeping what we had"); continue
            f = self._file(h)                       # hosts drop old logs: keep the union
            old = gzip.open(f, "rt").read().splitlines() if f.exists() else []
            rows = sorted({l: 1 for l in old + new}, key=lambda l: json.loads(l)[0])
            tmp = f.with_suffix(".part")
            with gzip.open(tmp, "wt") as g:
                g.write("\n".join(rows) + "\n")
            tmp.replace(f)
            rs = traffic.load(f, HOSTS[h]["units"])
            last = rs[-1][0] - 7200 if rs else 0    # an unfinished window waits for the next lap
            out[h] = [f"{h} {t:.0f}" for t in traffic.windows(rs, HOSTS[h]["start"], HOSTS[h].get("end", 1e18)) if t <= last]
        return out

    def run(self, arm, keys):
        ws = self._windows(keys)
        if arm in ("none", "teacher"):
            ws.sort(key=lambda w: -len(w().q))      # the slow ones first
            n = int(os.environ.get("LAB_PROCS") or max(1, (os.cpu_count() or 2) - 4))
            with get_context("fork").Pool(n) as p:
                yield from p.imap_unordered(_one, [(w, arm) for w in ws])
        else:
            for w, r in zip(ws, trial.run_many(ws, _writer(arm), EVERY)):
                yield w.key, r

    def explain(self, arm, key):
        """Each command given: what the teacher expected of it and what it really did."""
        w, = self._windows([key])
        decide = None if arm == "teacher" else _writer(arm)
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

    def similar(self, keys, out):
        """For `dataset --near OUT`."""
        cases = []
        for w in self._windows(keys):
            h = HOSTS[w.host]; rs = [r for r in ROWS[w.host] if w.t - 86400 <= r[0] < w.t + 7200]
            used = {r[1] for r in rs if r[0] >= w.t}
            cases.append([h["cards"], {u: h["units"][u] for u in used}, [r for r in rs if r[1] in used], w.t])
        with gzip.open(out, "wt") as f:
            json.dump(cases, f)

    def sources(self, loop, out):
        src, units, by = collections.defaultdict(list), {}, collections.defaultdict(list)
        for w in self._windows(loop.keys("learn")):
            by[w.host].append(w.t)
        for h, ts in by.items():
            units.update({u: v for u, v in HOSTS[h]["units"].items() if u not in units})
            for u, v in traffic.sources(ROWS[h], ts).items():
                src[u] += v
        with gzip.open(out, "wt") as f:
            json.dump(dict(sources=src, units=units), f)
        print({u: len(v) for u, v in src.items()})
