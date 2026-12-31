"""membership.py — who is on this host, and who has gone.

The broker's third pure brain. `planner.py` decides what should be resident;
this decides *whose reports count* in the first place. Same discipline: no I/O,
no ambient clock — time is passed in — so the whole state machine is testable
without a socket.

The problem it exists for: `HostBroker` took a static peer list, so a node that
existed was invisible until an operator edited `LIVESTACK_PEERS`, and a node
that had gone was polled forever with one log line per cycle and no record of
how long it had been absent. On node-b that produced 92,089 identical
"peer unreachable" lines and 9.2 MB of log while YakGrid arbitrated a single
peer and reported nothing wrong. See `_plans/peer-membership.md`.

The north star is that starting a model server is the only action required, so
`LIVESTACK_PEERS` survives here only as *seeds* — never as the way membership
is meant to work.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

# A peer learned from configuration. The operator said it ought to be here, so
# absence is worth reporting and the entry is never pruned — deleting it would
# silently undo that statement.
SOURCE_SEED = "seed"
# A peer that announced itself. It will announce again when it returns, so
# pruning costs nothing and is what keeps the roster bounded.
SOURCE_REGISTERED = "registered"

# How long the `hostd` broker lets a peer stay unseen before forgetting it, when
# `LIVESTACK_PEER_PRUNE_SECONDS` is not set. Long past `mia` (10 minutes), so an
# overnight outage is still a row an operator can see, and short enough that a
# renamed or moved node does not sit in `/fleet` as `mia` for a week.
DEFAULT_PRUNE_AFTER_S = 24 * 3600.0

FRESH = "fresh"
SUSPECT = "suspect"
MIA = "mia"


@dataclass(frozen=True)
class MembershipPolicy:
    """Thresholds. Ages are elapsed seconds from an injected clock, never a
    count of cycles — a stalled event loop must not manufacture absence."""

    suspect_after_s: float = 45.0
    mia_after_s: float = 600.0
    # None ⇒ pruning DISABLED. An unset window must never mean "delete on the
    # next deploy"; that is the rule a delete-shaped bound has to obey. (The
    # `hostd` daemon states its own default, `DEFAULT_PRUNE_AFTER_S`, in code and
    # logs it; this policy, used bare, still deletes nothing.)
    prune_after_s: Optional[float] = None
    # Whether a SEED may also be pruned once it has been unseen for the whole
    # window. Off by default: a seed is the operator's statement that a node
    # ought to exist. On, a seed that has not answered for the window is treated
    # as gone, and it is restored the way it first arrived -- the next broker
    # start re-reads the configuration, or the node announces itself.
    prune_seeds: bool = False
    max_peers: int = 32
    # Probe cadence by state. Backoff is what makes tolerating absent peers free
    # rather than costly, which is in turn what lets seeds be kept forever.
    fresh_probe_every_s: float = 0.0      # 0 ⇒ every cycle
    suspect_probe_every_s: float = 30.0
    mia_probe_every_s: float = 120.0


def policy_from_env(env) -> MembershipPolicy:
    """The `hostd` broker's thresholds from its environment.

    `LIVESTACK_PEER_PRUNE_SECONDS` deletes rather than rotates, so its default is
    a stated number (`DEFAULT_PRUNE_AFTER_S`, 24 h) that `hostd` logs at start,
    not an implied one: before it, a node that moved or was renamed stayed in
    `/fleet` as `mia` for as long as the broker ran (a week, in the field) and
    every consumer paid for the row. `0`/`off` disables it; anything else that is
    not a positive number RAISES rather than guessing. Seeds are pruned on the
    same window and come back with the next start of the broker, or when the
    node announces itself.
    """
    raw = (env.get("LIVESTACK_PEER_PRUNE_SECONDS") or "").strip().lower()
    if raw in ("0", "off", "none", "disabled"):
        prune_after_s: Optional[float] = None
    else:
        prune_after_s = float(raw) if raw else DEFAULT_PRUNE_AFTER_S
        if not prune_after_s > 0:
            raise ValueError(
                "LIVESTACK_PEER_PRUNE_SECONDS must be a positive number of seconds, "
                f"or 0/off to disable; got {raw!r}")
    return MembershipPolicy(
        suspect_after_s=float(env.get("LIVESTACK_PEER_SUSPECT_SECONDS", "45")),
        mia_after_s=float(env.get("LIVESTACK_PEER_MIA_SECONDS", "600")),
        prune_after_s=prune_after_s,
        prune_seeds=prune_after_s is not None,
        max_peers=int(env.get("LIVESTACK_MAX_PEERS", "32")),
    )


def classify(age_s: float, policy: MembershipPolicy) -> str:
    """Age → state. The only place the thresholds are compared."""
    if age_s >= policy.mia_after_s:
        return MIA
    if age_s >= policy.suspect_after_s:
        return SUSPECT
    return FRESH


def probe_interval(state: str, policy: MembershipPolicy,
                   override_s: Optional[float] = None) -> float:
    # The override is a fast re-probe cadence granted by an event-driven
    # demotion (see `PeerRoster.mark_degraded`). It never applies at mia: a
    # peer that has been gone for `mia_after_s` is not mid-recovery, and a
    # seed is never pruned, so without this line a long-dead mesh peer would
    # be re-dialled every few seconds forever.
    if state == MIA:
        return policy.mia_probe_every_s
    if override_s is not None:
        return override_s
    if state == SUSPECT:
        return policy.suspect_probe_every_s
    return policy.fresh_probe_every_s


@dataclass
class PeerRecord:
    key: str
    source: str
    last_seen: float
    registered_at: float
    last_probe: float = field(default=-1e9)
    host_id: Optional[str] = None
    device_id: Optional[str] = None
    # Where this node is, as its operator stated it (`LIVESTACK_NODE_REGION`).
    # `None` means unknown, which a region filter must read as "not this one"
    # rather than "any" — see `announce.node_region`.
    region: Optional[str] = None
    # Who this node is pooled FOR (`LIVESTACK_NODE_SCOPE` / the enrolling
    # hub's grant): {"kind": "owner"|"org"|"realm", "id": ...}. `None` is the
    # fleet default — a pooled node admits every owner.
    scope: Optional[dict] = None
    # The provisioning operation that CREATED this node, as the node itself
    # states it (`LIVESTACK_OPERATION_ID`, put there by the create call).
    # `None` for every node that was not provisioned by the fleet broker, which
    # is most of them.
    #
    # It exists so that "did my create succeed?" is answerable by CORRELATION
    # rather than by coincidence. Without it the only available evidence is "a
    # node became fresh around the right time", and on a live fleet something is
    # always becoming fresh around the right time — so an operation would go
    # green on another operation's machine, and a create that actually failed
    # would look like one that worked.
    operation_id: Optional[str] = None
    kinds: List[str] = field(default_factory=list)
    readiness: dict = field(default_factory=dict)
    # The state last REPORTED, so transitions can be detected and logged once
    # instead of once per cycle. "still gone" is not an event.
    reported_state: str = FRESH
    # EVENT-DRIVEN demotion (Phase 8, meshlink backbone): the instant a dial
    # failed with a NAMED degradation (tunnel down, relay quota), stamped by
    # `PeerRoster.mark_degraded`. Elevates fresh→suspect without waiting for
    # `suspect_after_s` of age — over a tunnel a refused door is a strong
    # signal, unlike an HTTP facade that blocks while busy. Age remains the
    # authority for mia (`only sustained unreachability drops placements`),
    # and one successful snapshot clears the demotion back to fresh.
    degraded_since: Optional[float] = None
    # A seed the broker GUESSED (hostd's localhost defaults, with no LIVESTACK_PEERS), not one an
    # operator configured, and whether any snapshot ever answered. A guess that never answered
    # is forgotten once it is `mia` (`prunable`) instead of being kept for the 24 h window and
    # brought back by every restart: zz-tower0 listed the retired chipgen's 127.0.0.1:8844 as a
    # refusing peer on every start (2026-12-04).
    guessed: bool = False
    ever_seen: bool = False
    # Fast re-probe cadence while event-degraded (None ⇒ the policy's
    # state-based cadence). Cleared with the demotion; never applied at mia.
    probe_override_s: Optional[float] = None

    def age(self, now: float) -> float:
        return max(0.0, now - self.last_seen)

    def state(self, now: float, policy: MembershipPolicy) -> str:
        by_age = classify(self.age(now), policy)
        if by_age == FRESH and self.degraded_since is not None:
            return SUSPECT
        return by_age


class RosterFull(Exception):
    """Registration refused under a named reason rather than growing: every
    slot is held by a peer that is not yet `mia` (or by a seed the policy does
    not let go)."""


class PeerRoster:
    """Membership state for one host's peers. Pure apart from the injected
    clock and the log callback."""

    def __init__(self, policy: Optional[MembershipPolicy] = None,
                 clock: Optional[Callable[[], float]] = None,
                 log: Callable[[str], None] = lambda *_: None,
                 on_transition: Optional[Callable[[PeerRecord, str, str], None]] = None,
                 on_evict: Optional[Callable[[str], None]] = None):
        self.policy = policy or MembershipPolicy()
        self._clock = clock or time.monotonic
        self._log = log
        # Called with (record, old_state, new_state) on each REPORTED change —
        # the same edge the log line rides, so a ledger emitter cannot become a
        # per-tick emitter by accident. "Still gone" is not an event here either.
        self._on_transition = on_transition
        # Called with the key of a peer that gave up its slot to a newcomer
        # (`_yield_stale_slot`), so the owner can forget whatever else it keeps
        # per peer — the same cleanup a prune does.
        self._on_evict = on_evict
        self._records: Dict[str, PeerRecord] = {}

    # -- population ----------------------------------------------------------

    def seed(self, key: str, **meta) -> PeerRecord:
        return self._upsert(key, SOURCE_SEED, **meta)

    def register(self, key: str, **meta) -> PeerRecord:
        return self._upsert(key, SOURCE_REGISTERED, **meta)

    def _upsert(self, key: str, source: str, **meta) -> PeerRecord:
        now = self._clock()
        rec = self._records.get(key)
        if rec is None:
            if len(self._records) >= self.policy.max_peers:
                self._yield_stale_slot(key)
            rec = PeerRecord(key=key, source=source, last_seen=now, registered_at=now)
            self._records[key] = rec
            self._log(f"[membership] {source} peer joined: {key}")
        else:
            # A seed that later self-registers stays a seed: the operator's
            # statement that it ought to exist outlives the node's own report.
            if rec.source != SOURCE_SEED:
                rec.source = source
        for k, v in meta.items():
            if v is not None and hasattr(rec, k):
                setattr(rec, k, v)
        # An announce REGISTERS; only a snapshot CERTIFIES.
        #
        # This used to call mark_seen(key) — "registration IS proof of life" —
        # and that sentence is true of the socket and false of the service.
        # `attach()` starts the registrar thread at import, before the server
        # binds, so a process that never becomes able to serve still announces
        # every 30 s and the renewal reset its age each time. Measured on
        # node-b 2026-09-05: polyasr was dead for 7 hours and listed
        # `fresh` throughout, because nothing but the announce was ever needed
        # to keep it there.
        #
        # A NEW record still gets `last_seen=now` at creation above — one grace
        # window of `suspect_after_s` in which to be snapshotted. A RENEWAL now
        # advances nothing, so the only path back to `fresh` is
        # `HostBroker.snapshot()` succeeding against the facade, which already
        # calls mark_seen. Seeds are unaffected; they were never certified by an
        # announce in the first place.
        return rec

    def drop(self, key: str) -> None:
        self._records.pop(key, None)

    def _yield_stale_slot(self, newcomer: str) -> None:
        """A full roster makes room for a newcomer by forgetting its stalest
        `mia` peer, or refuses (`RosterFull`) when no peer is `mia`.

        The cap exists to bound the roster, not to rank peers by arrival: on
        node-a 2026-11-01 the fleet broker's 32 slots were full, nine
        of them held by a host that had been down for hours, and the cap turned
        away a live depth-image facade while the 24 h prune window kept the
        dead rows. A peer unseen for `mia_after_s` has already lost its
        placements (only sustained unreachability drops them), so its slot is
        worth less than a node that is announcing right now.

        The same rows a prune may take are eligible — registered peers, and
        seeds only where `prune_seeds` says so — and like a prune, the evicted
        peer comes back the way it arrived: a registered node re-announces, a
        seed returns with the next broker start. Registered rows go before
        seeds, the longest unseen first.
        """
        now = self._clock()
        stale = [r for r in self._records.values()
                 if r.state(now, self.policy) == MIA
                 and (r.source == SOURCE_REGISTERED or self.policy.prune_seeds)]
        if not stale:
            raise RosterFull(
                f"roster is full ({self.policy.max_peers} peers, none mia); "
                f"refusing {newcomer}")
        victim = max(stale, key=lambda r: (r.source == SOURCE_REGISTERED, r.age(now)))
        del self._records[victim.key]
        self._log(f"[membership] roster full: {victim.key} ({victim.source}, unseen "
                  f"{victim.age(now):.0f}s) yields its slot to {newcomer}")
        if self._on_evict is not None:
            try:
                self._on_evict(victim.key)
            except Exception as exc:
                self._log(f"[membership] evict hook failed: {exc}")

    # -- liveness ------------------------------------------------------------

    def mark_seen(self, key: str) -> None:
        """A successful snapshot — the ONLY certification of life. Any single
        success returns a peer to fresh immediately: for *absence*, membership is
        a report, not a promise. For *presence* it is the other way round —
        presence needs proof, and an announce is not one (see `_upsert`)."""
        rec = self._records.get(key)
        if rec is None:
            return
        now = self._clock()
        rec.last_seen = now
        rec.last_probe = now
        rec.ever_seen = True
        # Recovery clears an event-driven demotion along with everything else:
        # the fast re-probe cadence exists to FIND this moment, not to outlive it.
        rec.degraded_since = None
        rec.probe_override_s = None
        self._note_transition(rec, FRESH)

    def mark_degraded(self, key: str, *, probe_every_s: Optional[float] = None) -> None:
        """A probe failed with a NAMED degradation (mesh_tunnel_down,
        relay_quota) — the dial died at the relay door, so the node was never
        asked. Demote on the EVENT rather than after `suspect_after_s` of
        silence: a tunnel-down is a strong, attributable signal, and the fast
        re-probe is what catches a relay restart within seconds instead of
        discovering it at the next age threshold. Placements are untouched —
        `_remembered_peer` keeps them until mia exactly as for an age-based
        suspect. Idempotent per episode: the transition fires once, and
        `mark_seen` is the only way back to fresh."""
        rec = self._records.get(key)
        if rec is None:
            return
        now = self._clock()
        rec.last_probe = now
        if probe_every_s is not None:
            rec.probe_override_s = float(probe_every_s)
        if rec.degraded_since is None:
            rec.degraded_since = now
        self._note_transition(rec, rec.state(now, self.policy))

    def mark_probed(self, key: str) -> None:
        """A probe was attempted and failed. Records the attempt so backoff
        works, WITHOUT advancing last_seen — a failure is not evidence of life."""
        rec = self._records.get(key)
        if rec is None:
            return
        rec.last_probe = self._clock()
        self._note_transition(rec, rec.state(self._clock(), self.policy))

    def _note_transition(self, rec: PeerRecord, new_state: str) -> None:
        if new_state == rec.reported_state:
            return
        old = rec.reported_state
        rec.reported_state = new_state
        if new_state == FRESH:
            self._log(f"[membership] {rec.key} is back ({old} → fresh)")
        else:
            self._log(f"[membership] {rec.key} {old} → {new_state} "
                      f"(unseen {rec.age(self._clock()):.0f}s)")
        if self._on_transition is not None:
            try:
                self._on_transition(rec, old, new_state)
            except Exception as exc:
                # Observability must never take membership with it.
                self._log(f"[membership] transition hook failed: {exc}")

    def tick(self) -> None:
        """Re-evaluate every peer and log whatever changed.

        Without this, state is derived on READ but announced only on WRITE, so a
        peer could sit at `mia` in `GET /peers` having never produced a log line
        — and if probing stopped altogether, the whole roster could rot in
        silence. That is the exact failure this module exists to end, so the
        sweep cannot depend on probes still happening.
        """
        now = self._clock()
        for rec in list(self._records.values()):
            self._note_transition(rec, rec.state(now, self.policy))

    # -- reads ---------------------------------------------------------------

    def due_for_probe(self, key: str) -> bool:
        rec = self._records.get(key)
        if rec is None:
            return True
        now = self._clock()
        interval = probe_interval(rec.state(now, self.policy), self.policy,
                                  override_s=rec.probe_override_s)
        return (now - rec.last_probe) >= interval

    def probe_soon(self) -> None:
        """Something has changed on this host: ask the silent nodes at the next pass, whatever their turn."""
        now = self._clock()
        for rec in list(self._records.values()):
            if rec.state(now, self.policy) != FRESH:
                rec.last_probe = float("-inf")

    def state_of(self, key: str) -> str:
        rec = self._records.get(key)
        if rec is None:
            return MIA
        return rec.state(self._clock(), self.policy)

    def snapshot(self) -> List[dict]:
        now = self._clock()
        return [
            {
                "peer": r.key,
                "source": r.source,
                "state": r.state(now, self.policy),
                "unseen_seconds": round(r.age(now), 1),
                "host_id": r.host_id,
                "device_id": r.device_id,
                "region": r.region,
                "scope": r.scope,
                "operation_id": r.operation_id,
                "kinds": list(r.kinds),
                "readiness": dict(r.readiness),
            }
            for r in sorted(self._records.values(), key=lambda r: r.key)
        ]

    # -- bounds --------------------------------------------------------------

    def prunable(self) -> List[str]:
        """Peers gone long enough to forget: registered ones, and seeds only
        where the policy says so (`prune_seeds`). An unset window disables
        pruning entirely."""
        window = self.policy.prune_after_s
        now = self._clock()
        # A guessed seed that never answered: gone at `mia`, whatever the prune window.
        guesses = [r.key for r in self._records.values()
                   if r.guessed and not r.ever_seen and r.age(now) >= self.policy.mia_after_s]
        if window is None:
            return guesses
        return guesses + [r.key for r in self._records.values()
                          if r.key not in guesses
                          and (r.source == SOURCE_REGISTERED or self.policy.prune_seeds)
                          and r.age(now) >= window]
