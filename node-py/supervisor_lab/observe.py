"""What the supervisor reads. YakGrid does the arithmetic; the text only states facts it has observed."""
from __future__ import annotations

from .sim import Sim


def _t(s: float) -> str:
    s = max(0, s)
    return f"{s:.0f}s" if s < 100 else f"{s / 60:.0f}m"


def text(sim: Sim, last_visit: float | None = None) -> str:
    now, out = sim.now, []
    out.append("Last visit: " + (f"{_t(now - last_visit)} ago." if last_visit is not None else "none."))
    for c, cap in sim.cards.items():
        free = cap - sim.used(c)
        l = f"{c}: {cap:.0f}GB, {free:.1f} free"
        if sim.foreign[c] > .5:
            l += f", {sim.foreign[c]:.0f} taken by another program"
        if sim.lease.get(c, 0) > now:
            l += f", reserved by others for {_t(sim.lease[c] - now)}"
        out.append(l)
    for k, s in sim.specs.items():
        rs = [r for r in sim.res.values() if r.spec.kind == k]
        l = f"{k} {s.cls} {sim.known_gb[k]:.0f}GB loads in {_t(sim.known_load[k])}, stays {_t(sim.idle_s(k))}: "
        if not rs:
            l += "not loaded"
        for r in rs:
            if r.loading:
                l += f"loading on {r.dev} for {_t(now - r.at)}"
                if now - r.at > 1.5 * sim.known_load[k]:
                    l += ", late"
            else:
                l += f"on {r.dev}, " + ("busy" if r.running else f"idle {_t(now - r.last)}")
                if r.gb(now) > s.gb * 1.05:
                    l += f", using {r.gb(now):.0f}GB, declared {s.gb:.0f}"
        n5 = sum(1 for t, c in sim.arrivals if c == k and t > now - 300)
        n30 = sum(1 for t, c in sim.arrivals if c == k and t > now - 1800)
        out.append(l + f"; asked {n5} in 5m, {n30} in 30m")
    small = {}
    for j in sim.jobs.values():
        if j.items == 1 and j.state == "waiting":
            small.setdefault(j.kind, []).append(j)
    for k, js in small.items():
        old = min(js, key=lambda j: j.at)
        l = f"Waiting for {k}: {len(js)}, oldest {_t(now - old.at)}"
        out.append(l + (f", gives up at {_t(old.patience)}" if old.patience else ""))
    for j in list(sim.jobs.values()):
        if j.items == 1 and j.state == "waiting":
            continue
        left = (j.items - j.done) * j.est_s
        l = f"{j.id} {j.kind} {'bulk' if j.items > 1 else 'single'}: "
        if j.state == "running":
            run = now - j.start
            l += f"running, about {_t(left - min(run, j.est_s))} left"
            l += f", next stop in {_t(j.est_s - run)}" if run <= j.est_s * 1.3 else \
                f", item expected {_t(j.est_s)}, now at {_t(run)}"
        elif j.held_until > now:
            l += f"held for {_t(j.held_until - now)}, about {_t(left)} left"
        else:
            l += f"waiting {_t(now - j.since)}, about {_t(left)} left"
        out.append(l + ("" if j.safe else ", must not be cancelled"))
    for c in sim.cons.values():
        out.append(f"{c.id}: {c.verb} {c.target}" + (f" {c.gb:.0f}" if c.gb else "") + f", {_t(c.until - now)} left")
    for t, k, a, b in [e for e in sim.log if e[1] in ("refused", "command") or (e[1] == "unload" and "memory" in e[3])][-3:]:
        if now - t < 900:
            out.append(f"{_t(now - t)} ago: " + {"refused": f"{b} request refused", "command": f"you said {a}",
                                               "unload": f"{a} died, out of memory"}[k])
    for t, tx, _, _, when in sim.notes[-3:]:
        if when > now - 1800:
            out.append(f"Note: {tx}, " + (f"in {_t(when - now)}" if when > now else f"since {_t(now - when)}"))
    return "\n".join(out)
