"""The supervisor's language: one line, common words, short labels, `none` by default.

    line    = "none" | command *2("; " command)
    keep    M2 20m          do not unload M2, or evict it, for a while
    load    M2 C1           load M2 on card C1, using free memory only
    drop    M2              unload M2 if it is idle
    reserve speech 7 20m    only speech may use 7 GB of the largest card
    pause   J1|bulk|tts 10m start no new item of it
    yield   J1 10m          finish the current item, step aside, continue after 10m at the latest
    cancel  J1 10m          stop now, lose the current item, run it again after 10m
    lift    R1              end an earlier constraint

`keep` and `reserve` hold off bulk work and equal or less important callers. They never block a person
waiting for something more important, so no line can turn speech away to hold room for a chat model. Any hold that is not for speech gives
way to a single request that has waited a minute: a wrong guess costs a minute, not the whole hold.

Every command is checked here before it changes anything; an invalid one does nothing.
A held job always comes back by itself: that promise is the simulator's (YakGrid's), not the model's.
"""
from __future__ import annotations

import re
from typing import List, Tuple

from .sim import Constraint, Sim

MINUTES = (2, 5, 10, 20, 60)
HOLDS = (5, 20)                     # what the teacher tries; an hour outlives everything it can foresee
CLASSES = ("speech", "llm", "tts", "image", "embed")
GRAMMAR = r'''root ::= "none" | cmd ("; " cmd)? ("; " cmd)?
cmd ::= "keep " m " " t | "load " m " " c | "drop " m | "reserve " cls " " n " " t | "pause " (j | m | cls | "bulk") " " t | ("yield " | "cancel ") j " " t | "lift " r
m ::= "M" [1-9] [0-9]?
c ::= "C" [1-9]
j ::= "J" [1-9] [0-9]? [0-9]? [0-9]?
r ::= "R" [1-9] [0-9]? [0-9]?
n ::= [1-9] [0-9]?
t ::= ("2" | "5" | "10" | "20" | "60") "m"
cls ::= "speech" | "llm" | "tts" | "image" | "embed"
'''


def parse(line: str) -> List[Tuple[str, ...]]:
    line = line.strip()
    if line == "none":
        return []
    out = []
    for part in line.split("; "):
        for pat in (r"(keep) (M\d+) (\d+)m", r"(load) (M\d+) (C\d)", r"(drop) (M\d+)", r"(lift) (R\d+)",
                    rf"(reserve) ({'|'.join(CLASSES)}) (\d+) (\d+)m",
                    rf"(pause) (J\d+|M\d+|bulk|{'|'.join(CLASSES)}) (\d+)m", r"(yield|cancel) (J\d+) (\d+)m"):
            m = re.fullmatch(pat, part)
            if m:
                out.append(m.groups())
                break
        else:
            raise ValueError(f"not a command: {part!r}")
    if len(out) > 3:
        raise ValueError("more than three commands")
    return out


def refuse(sim: Sim, c: Tuple[str, ...]) -> str:
    """Why YakGrid rejects this command now, or '' when it is allowed."""
    v = c[0]
    if v in ("keep", "load", "drop") and c[1] not in sim.specs:
        return "no such model"
    if v in ("keep", "reserve", "pause", "yield", "cancel") and int(c[-1]) not in MINUTES:
        return "unsupported duration"
    res = [r for r in sim.res.values() if len(c) > 1 and r.spec.kind == c[1]]
    if v == "keep" and not res:
        return "not loaded"
    if v == "drop" and not [r for r in res if not r.running and not r.loading]:
        return "not idle"
    if v == "load":
        if c[2] not in sim.cards:
            return "no such card"
        if res:
            return "already loaded"
        if sim.lease.get(c[2], 0) > sim.now:
            return "card is reserved"
        loading = sum(sim.known_gb[r.spec.kind] for r in sim.res.values() if r.dev == c[2] and r.loading)
        if sim.cards[c[2]] - sim.used(c[2]) - loading < sim.known_gb[c[1]]:
            return "no free memory"
    if v == "reserve" and int(c[2]) >= max(sim.cards.values()):
        return "larger than any card"
    if v == "pause" and c[1] == "speech":
        return "speech is never paused"
    if v == "lift" and c[1] not in sim.cons:
        return "no such constraint"
    if v in ("yield", "cancel") or (v == "pause" and c[1][0] == "J"):
        j = sim.jobs.get(c[1])
        if not j:
            return "no such job"
        if sim.specs[j.kind].cls == "speech":
            return "speech is never paused"
        if v != "pause" and j.state != "running":
            return "not running"
        if v == "yield" and j.items - j.done < 2:
            return "no stop point left"
        if v == "cancel" and not j.safe:
            return "not safe to restart"
    return ""


def refuse_all(sim: Sim, line: str) -> bool:
    """True when nothing in this line would take effect."""
    return len(apply(sim.fork(), line)) >= max(1, line.count(";") + 1)


def apply(sim: Sim, line: str) -> List[str]:
    """Apply a line; returns the reasons for whatever was rejected."""
    try:
        cmds = parse(line)
    except ValueError as e:
        return [str(e)]
    bad = []
    for c in cmds:
        why = refuse(sim, c)
        if why:
            bad.append(f"{' '.join(c)}: {why}")
            continue
        v, sim.n["commands"] = c[0], sim.n["commands"] + 1
        sim.log.append((sim.now, "command", " ".join(c), ""))
        if v in ("keep", "reserve", "pause"):
            for k in [k for k, x in sim.cons.items() if (x.verb, x.target) == (v, c[1])]:
                del sim.cons[k]                     # the newest wins; they never pile up
            sim.cid += 1
            until = sim.now + 60 * int(c[-1])
            sim.cons[f"R{sim.cid}"] = Constraint(f"R{sim.cid}", v, c[1], until,
                                                 float(c[2]) if v == "reserve" else 0.0)
            sim.push(until + .01, "plan")
        elif v == "lift":
            del sim.cons[c[1]]
        elif v == "load":
            sim._load(c[1], c[2])
        elif v == "drop":
            for r in [r for r in sim.res.values() if r.spec.kind == c[1] and not r.running and not r.loading]:
                sim._evict(r, "dropped")
        else:
            j = sim.jobs[c[1]]
            j.held_until = sim.now + 60 * int(c[2])
            sim.push(j.held_until + .01, "plan")
            r = sim.res[(j.kind, j.dev)]
            if v == "cancel":
                sim._stop(j)
                if not r.running:
                    sim._evict(r, "cancelled")
            elif len(r.running) == 1:
                r.leave = True
    if len(bad) < len(cmds):
        sim._plan()
    return bad


def options(sim: Sim) -> List[str]:
    """A bounded set of sensible lines for this moment, for the searching teacher. Not the whole language."""
    out = ["none"]
    single = []
    for r in sim.res.values():
        if not r.loading:
            single += [f"keep {r.spec.kind} {m}m" for m in HOLDS]
            if not r.running:
                single.append(f"drop {r.spec.kind}")
    loaded = {r.spec.kind for r in sim.res.values()}
    for k in sim.specs:
        if k not in loaded:
            single += [f"load {k} {c}" for c in sim.cards]
    for s in {s.cls: s for s in sim.specs.values() if s.cls in ("speech", "llm")}.values():
        single += [f"reserve {s.cls} {int(sim.known_gb[s.kind] + .999)} {m}m" for m in HOLDS]
    stops = []
    for j in sim.jobs.values():
        if j.state == "running":
            stops += [f"{v} {j.id} {m}m" for v in ("yield", "cancel") for m in (2, 10)]
    if any(j.items > 1 for j in sim.jobs.values()):
        single += ["pause bulk 5m", "pause bulk 20m"]
    single += [f"lift {c}" for c in sim.cons]
    ok = lambda l: all(not refuse(sim, c) for c in parse(l))
    single, stops = [l for l in single if ok(l)], [l for l in stops if ok(l)]
    out += single + stops
    speech = next((s for s in sim.specs.values() if s.cls == "speech"), None)
    if speech:                                      # making room, then using it
        rs = f"reserve speech {int(sim.known_gb[speech.kind] + .999)} 20m"
        out += [f"{l}; {rs}" for l in stops + [l for l in single if l.startswith(("pause", "drop"))]]
    return list(dict.fromkeys(out))
