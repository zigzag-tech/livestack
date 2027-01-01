"""A fake-clock world around YakGrid's REAL planner (`livestack_node.planner.plan`).

What is real: every grant, load, eviction and deferral comes from `plan()`.
What is simulated: the clock, the workers, the callers, and the HIDDEN TRUTHS the planner
and the supervisor never see directly (true item length, load time and memory).

Cost, in seconds of a person's waiting (owner's settings, 2026-12-31): a waiting job costs its
weight per second; a refusal costs 200 x weight; an idle resident unit costs 0.6 per GB-hour.
Work thrown away by a cancel is charged as the delay it causes.
"""
from __future__ import annotations

import copy
import heapq
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from livestack_node.planner import (Device, Evict, Grant, Load, Placement, PlannerPolicy, Request,
                                    Residency, Unit, WorldState, plan)

GB = 1e9
REFUSE, RENT = 200.0, 0.6 / 3600
HOLD_S = 60.0                      # a hold delays one person's request at most this long, whatever it was for
RETRY_S = 10.0                     # a deferred caller asks again
IDLE_S = {"speech": 900.0}         # today's idle timers; everything else 60 s


@dataclass
class Spec:
    kind: str
    cls: str                       # speech, llm, tts, image, embed
    gb: float                      # DECLARED memory
    load_s: float                  # expected load time
    priority: int
    weight: float
    conc: int = 1
    true_gb: float = 0.0           # hidden
    true_load_s: float = 0.0       # hidden
    grow_s: float = 0.0            # hidden: seconds of residence over which it reaches true_gb


@dataclass
class Job:
    id: str
    kind: str
    at: float
    items: int
    est_s: float                   # expected seconds per item
    true_s: float                  # hidden
    weight: float
    patience: Optional[float] = None
    safe: bool = True              # may be cancelled and run again
    done: int = 0
    since: float = 0.0             # when the current item started waiting
    start: Optional[float] = None  # when the current item started running
    dev: Optional[str] = None
    held_until: float = 0.0
    state: str = "new"             # new, waiting, running, done, refused
    gen: int = 0


@dataclass
class Resident:
    spec: Spec
    dev: str
    at: float
    ready_at: float
    loading: bool = True
    served: bool = False
    last: float = 0.0
    running: Dict[str, float] = field(default_factory=dict)
    leave: bool = False
    gen: int = 0

    def gb(self, now: float) -> float:
        s = self.spec
        if s.true_gb <= s.gb or s.grow_s <= 0:
            return s.true_gb
        return s.gb + (s.true_gb - s.gb) * min(1.0, max(0.0, now - self.ready_at) / s.grow_s)


@dataclass
class Constraint:
    id: str
    verb: str                      # keep, reserve, pause
    target: str
    until: float
    gb: float = 0.0


class Sim:
    def __init__(self, specs: List[Spec], cards: Dict[str, float], learn: bool = True,
                 idle: str = "today", policy: Optional[PlannerPolicy] = None):
        self.specs = {s.kind: s for s in specs}
        self.cards = dict(cards)
        self.learn = learn         # mechanical: remember measured memory, as the node ledger does
        self.idle = idle
        self.policy = policy or PlannerPolicy()
        self.now, self.retry_s = 0.0, RETRY_S
        self.jobs: Dict[str, Job] = {}
        self.res: Dict[tuple, Resident] = {}
        self.cons: Dict[str, Constraint] = {}
        self.known_gb = {s.kind: s.gb for s in specs}
        self.known_load = {s.kind: s.load_s for s in specs}
        self.foreign = {c: 0.0 for c in cards}
        self.lease: Dict[str, float] = {}          # card -> end of an exclusive reservation
        self.notes: List[tuple] = []               # (time said, text, structured event)
        self.evicted: Dict[str, float] = {}
        self.arrivals: List[tuple] = []            # (t, kind)
        self.past: Optional[List[tuple]] = None    # (t, kind, items) seen so far, from before 0 on, if recorded
        self.log: List[tuple] = []
        self.cost = dict(wait=0.0, refused=0.0, rent=0.0, redo=0.0)
        self.n = dict(jobs=0, refused=0, loads=0, evicts=0, crashes=0, commands=0, plans=0)
        self.q: List[tuple] = []
        self.seq = 0
        self.cid = 0
        self._plan_at = None

    def tick(self) -> int:
        self.seq += 1
        return self.seq

    # ---- driving -------------------------------------------------------------------------
    def push(self, t, what, arg=None):
        heapq.heappush(self.q, (t, self.tick(), what, arg))

    def add(self, job: Job):
        self.push(job.at, "arrive", job)

    def fork(self) -> "Sim":
        f = copy.copy(self)
        f.specs = {k: copy.copy(v) for k, v in self.specs.items()}
        f.jobs = {k: copy.copy(v) for k, v in self.jobs.items()}
        f.cons = {k: copy.copy(v) for k, v in self.cons.items()}
        f.res = {}
        for k, v in self.res.items():
            f.res[k] = x = copy.copy(v)
            x.spec, x.running = f.specs[v.spec.kind], dict(v.running)
        for a in ("cards", "known_gb", "known_load", "foreign", "lease", "evicted", "cost", "n"):
            setattr(f, a, dict(getattr(self, a)))
        for a in ("notes", "arrivals", "log"):
            setattr(f, a, list(getattr(self, a)))
        f.past = None if self.past is None else list(self.past)
        # A queued arrival carries its Job object: a fork must not start the original's job.
        f.q = [(t, i, w, copy.copy(x) if w == "arrive" else x) for t, i, w, x in self.q]
        return f

    def total(self) -> float:
        return sum(self.cost.values())

    def run(self, until: float):
        while self.q and self.q[0][0] <= until:
            t, _, what, arg = heapq.heappop(self.q)
            self._pass(t)
            getattr(self, "_on_" + what)(arg)
            if what != "plan" and (not self.q or self.q[0][0] > t or self.q[0][2] == "plan"):
                self._plan()
        self._pass(until)

    def _pass(self, t):
        dt = t - self.now
        if dt <= 0:
            return
        for j in self.jobs.values():
            if j.state == "waiting":
                self.cost["wait"] += j.weight * dt
        for r in self.res.values():
            if not r.loading and not r.running:
                self.cost["rent"] += RENT * r.gb(t) * dt
        self.now = t

    # ---- events --------------------------------------------------------------------------
    def _on_arrive(self, j: Job):
        self.jobs[j.id] = j
        j.state, j.since = "waiting", self.now
        self.n["jobs"] += 1
        self.arrivals.append((self.now, j.kind))
        if self.past is not None:
            self.past.append((self.now, j.kind, j.items))
        if j.patience:
            self.push(self.now + j.patience, "impatient", (j.id, j.gen))

    def _on_impatient(self, a):
        j = self.jobs.get(a[0])
        if j and j.state == "waiting" and j.done == 0 and j.gen == a[1]:
            j.state = "refused"
            self.cost["refused"] += REFUSE * j.weight
            self.n["refused"] += 1
            self.log.append((self.now, "refused", j.id, self.specs[j.kind].cls))
            del self.jobs[j.id]

    def _on_ready(self, a):
        r = self.res.get(a[0])
        if r and r.gen == a[1]:
            r.loading, r.last = False, self.now
            self.known_load[r.spec.kind] = r.ready_at - r.at
            self.push(self.now + self.idle_s(r.spec.kind) + .01, "idle", (a[0], r.gen))

    def _on_done(self, a):
        j = self.jobs.get(a[0])
        if not j or j.gen != a[1] or j.state != "running":
            return
        r = self.res[(j.kind, j.dev)]
        r.running.pop(j.id, None)
        r.last, r.served = self.now, True
        j.done, j.start, j.dev, j.gen = j.done + 1, None, None, j.gen + 1
        if j.done >= j.items:
            j.state = "done"
            del self.jobs[j.id]
        else:
            j.state, j.since = "waiting", self.now
        if self.learn:
            self.known_gb[j.kind] = max(self.known_gb[j.kind], r.gb(self.now))
        if r.leave and not r.running:
            self._evict(r, "stepped aside")
        else:
            self.push(self.now + self.idle_s(r.spec.kind) + .01, "idle", ((r.spec.kind, r.dev), r.gen))

    def _on_idle(self, a):
        r = self.res.get(a[0])
        if r and r.gen == a[1] and not r.running and not r.loading:
            c = self._keep(r.spec.kind)
            if c:
                self.push(c.until + .01, "idle", a)
            elif self.now - r.last >= self.idle_s(r.spec.kind):
                self._evict(r, "idle")

    def _on_foreign(self, a):
        self.foreign[a[0]] = a[1]
        self._overflow()

    def _on_lease(self, a):
        self.lease[a[0]] = a[1]
        self.push(a[1] + .01, "plan")

    def _on_note(self, a):
        self.notes.append((self.now,) + a)

    def _on_plan(self, _):
        self._plan_at = None
        self._plan()

    # ---- workers -------------------------------------------------------------------------
    def idle_s(self, kind):
        """How long this model stays loaded after its last use."""
        spec = self.specs[kind]
        base = IDLE_S.get(spec.cls, 60.0)
        if self.idle == "breakeven":
            l = self.known_load[kind]
            hurt = REFUSE if spec.cls == "speech" and l > 20 else l
            return max(base, hurt * spec.weight / (RENT * self.known_gb[kind]))
        return base

    def _keep(self, kind):
        return next((c for c in self.cons.values() if c.verb == "keep" and c.target == kind
                     and c.until > self.now), None)

    def _evict(self, r, why):
        for jid in list(r.running):                 # only a cancel or a crash gets here busy
            self._stop(self.jobs[jid])
        self.res.pop((r.spec.kind, r.dev), None)
        self.evicted[r.spec.kind] = self.now
        self.n["evicts"] += 1
        self.log.append((self.now, "unload", r.spec.kind, why))

    def _stop(self, j: Job):
        lost = self.now - (j.start or self.now)
        self.cost["redo"] += j.weight * lost
        r = self.res.get((j.kind, j.dev))
        if r:
            r.running.pop(j.id, None)
        j.state, j.start, j.dev, j.since, j.gen = "waiting", None, None, self.now, j.gen + 1

    def used(self, card):
        return self.foreign[card] + sum(r.gb(self.now) for r in self.res.values()
                                        if r.dev == card and not r.loading)

    def _overflow(self):
        """Real memory ran out: the process that grew or arrived last dies, as on a real card."""
        for c, cap in self.cards.items():
            while self.used(c) > cap + 1e-6:
                rs = [r for r in self.res.values() if r.dev == c and not r.loading]
                if not rs:
                    break
                r = max(rs, key=lambda r: (r.gb(self.now) - r.spec.gb, r.at))
                self.n["crashes"] += 1
                self._evict(r, "ran out of memory")

    # ---- the real planner ----------------------------------------------------------------
    def _unit(self, s: Spec, kept: bool) -> Unit:
        # A residency floor is not enough for `keep`: an impatient request may end it early.
        kept = kept and any(r.spec.kind == s.kind for r in self.res.values())
        return Unit(s.kind, {"vram_bytes": self.known_gb[s.kind] * GB}, priority=s.priority,
                    reload_cost=self.known_load[s.kind], min_residency_s=15.0,
                    residency=Residency.HARD_PIN if kept else Residency.UNPINNED)

    def paused(self, j: Job) -> bool:
        if j.held_until > self.now:
            return True
        cls = self.specs[j.kind].cls
        return any(c.verb == "pause" and c.until > self.now and
                   c.target in (j.id, j.kind, cls, "bulk" if j.items > 1 else "") for c in self.cons.values())

    def world(self, jobs: List[Job], extra=None, queued=(), kept=()) -> WorldState:
        ds = []
        for c, cap in self.cards.items():
            rsv = (extra or {}).get(c, 0.0)
            ds.append(Device(c, "h", {"vram_bytes": cap * GB}, reserved={"vram_bytes": rsv * GB}))
        q, wait = {}, {}
        for j in queued:
            q[j.kind] = q.get(j.kind, 0) + 1
        for j in (*jobs, *queued):
            wait[j.kind] = wait.get(j.kind, 0) + 1
        ps = tuple(Placement(r.spec.kind, r.dev, loaded_at=r.at, busy=bool(r.running), leases=len(r.running),
                             loading=r.loading, served=r.served, last_busy_at=self.now if r.running else r.last,
                             queued=q.get(r.spec.kind, 0)) for r in self.res.values())
        free = {}
        for c, cap in self.cards.items():
            free[c] = {"vram_bytes": (cap - self.used(c)) * GB}
        return WorldState(tuple(ds), {k: self._unit(s, k in kept) for k, s in self.specs.items()}, ps,
                          tuple(Request(j.id, j.kind, owner=j.id, created_at=j.since,
                                        wait_budget_s=max(1.0, j.at + j.patience - self.now) if j.patience
                                        and not j.done else 3600.0) for j in jobs),
                          now=self.now, last_evicted_at=dict(self.evicted), measured_free=free,
                          load_s=dict(self.known_load),
                          demand={k: float(n) for k, n in wait.items()},
                          device_leases={c: {"state": "exclusive", "owner": "other", "expires_at": e}
                                         for c, e in self.lease.items() if e > self.now})

    def _plan(self):
        self._overflow()
        for c in [c for c in self.cons.values() if c.until <= self.now]:
            del self.cons[c.id]
        live = [j for j in self.jobs.values() if j.state == "waiting" and not self.paused(j)]
        # `keep` and `reserve` hold off bulk work and equal or less important callers, never someone
        # waiting for something more important. Each group of callers that sees the same holds is
        # planned by itself, the most important first.
        prio = {}
        for x in self.specs.values():
            prio[x.cls] = min(x.priority, prio.get(x.cls, x.priority))
        def binds(j, p):
            return j.items > 1 or self.specs[j.kind].priority >= p
        def spent(j, cls):
            return j.items == 1 and cls != "speech" and self.now - j.since >= HOLD_S
        by = {}
        for j in sorted(live, key=lambda j: self.specs[j.kind].priority):
            cls = self.specs[j.kind].cls
            rs = tuple(c.id for c in self.cons.values()
                       if c.verb == "reserve" and c.target != cls and binds(j, prio.get(c.target, 0))
                       and not spent(j, c.target))
            ks = tuple(c.target for c in self.cons.values()
                       if c.verb == "keep" and binds(j, self.specs[c.target].priority)
                       and not spent(j, self.specs[c.target].cls))
            by.setdefault((rs, ks), []).append(j)
        card = max(self.cards, key=self.cards.get)
        groups = []
        for (rs, ks), js in by.items():
            cs = [self.cons[i] for i in rs]
            fav = {c.target for c in cs}
            top = min((prio.get(c.target, 0) for c in cs), default=0)
            on = [r.spec for r in self.res.values() if r.dev == card]
            have = sum(self.known_gb[x.kind] for x in on if x.cls in fav)
            above = sum(self.known_gb[x.kind] for x in on if x.cls not in fav and x.priority < top)
            gb = min(sum(c.gb for c in cs) - have, self.cards[card] - have - above)
            groups.append((js, {card: max(0.0, gb)} if cs else None, ks))
        for js, extra, ks in groups:
            # A caller of a loaded, fully busy model waits in that model's own queue: it asks the
            # planner nothing, and counts there as `Placement.queued`.
            full = {r.spec.kind for r in self.res.values() if r.loading or len(r.running) >= r.spec.conc}
            queued = [j for j in js if j.state == "waiting" and j.kind in full]
            js = [j for j in js if j.state == "waiting" and j.kind not in full]
            if js:
                self._apply(plan(self.world(js, extra, queued, ks), self.policy))
        if any(j.state == "waiting" for j in self.jobs.values()) and self._plan_at is None:
            nxt = [j.held_until for j in self.jobs.values() if j.held_until > self.now]
            self._plan_at = self.now + self.retry_s
            if nxt and not [j for j in self.jobs.values() if j.state == "waiting" and not self.paused(j)]:
                self._plan_at = max(self._plan_at, min(nxt) + .01)
            self.push(self._plan_at, "plan")

    def _apply(self, p):
        self.n["plans"] += 1
        for a in p.of(Evict):
            r = self.res.get((a.kind, a.device_id))
            if r and not r.running:
                self._evict(r, a.reason)
        for a in p.of(Load):
            if (a.kind, a.device_id) not in self.res:
                self._load(a.kind, a.device_id)
        for a in p.of(Grant):
            j, r = self.jobs.get(a.request_id), self.res.get((a.kind, a.device_id))
            if j and r and not r.loading and j.state == "waiting" and len(r.running) < r.spec.conc:
                j.state, j.start, j.dev = "running", self.now, r.dev
                r.running[j.id] = self.now
                self.push(self.now + j.true_s, "done", (j.id, j.gen))

    def _load(self, kind, card):
        s = self.specs[kind]
        r = Resident(s, card, self.now, self.now + s.true_load_s, gen=self.tick())
        self.res[(kind, card)] = r
        self.n["loads"] += 1
        self.log.append((self.now, "load", kind, card))
        self.push(r.ready_at, "ready", ((kind, card), r.gen))
