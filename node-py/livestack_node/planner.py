"""planner.py — generalized resource-aware, priority-preemptive placement planner.

The brain livestack uses to decide **what is resident where** when demand exceeds
capacity. It is a *pure function* of a :class:`WorldState` -> :class:`Plan` (an
ordered list of actions): no I/O, no device calls, an injectable ``now``. The same
``plan()`` governs one GPU, one host, or the whole mesh — federation only changes
how the WorldState is *assembled* and how the resulting actions are *dispatched*
(see ``_plans/resource-planner.md``). That is what makes this a generalized
livestack capability rather than a GPU-specific hack.

Generalized over RESOURCES: a footprint/capacity is a vector of named scalar
dimensions — ``{"vram_bytes": ...}`` today, plus ``ram_bytes`` / ``cpu`` /
``npu`` / ``license_slots`` / ``throughput`` tomorrow — so the same planner
schedules GPU residence now and any finite resource later.

Residency tiers (mirror ``polycore.ResidencyPolicy`` but kept dependency-free):

* ``HARD_PIN``  — fleet keeps >= ``min_resident`` warm; never preempted, never the
  last replica evicted. (e.g. ASR.)
* ``SOFT_PIN``  — preferred-warm but **preemptible** under pressure; restored when
  the pressure settles (with hysteresis). (e.g. TTS.)
* ``UNPINNED``  — pure demand residence; first evicted, last restored. (e.g. chipgen.)

Two anti-pathology guards are built in:

* **anti-thrash**: a freshly-loaded unit is protected by ``min_residency_s`` before
  it may be preempted; a preempted SOFT_PIN waits ``restore_debounce_s`` after the
  pressure releases before it is restored.
* **anti-starvation**: a deferred request's *effective* priority ages upward the
  longer it waits, so low-priority work cannot be starved forever.

Default preemption is **idle-only**: a unit that holds an active (heartbeating)
lease is never preempted — you wait for it or place elsewhere. Trading time for
space (时间换空间) is expressed as :class:`Defer`. A unit whose work never pauses is
asked to finish and step aside (:class:`Yield`), never interrupted. Set ``allow_busy_preemption`` to
let a strictly-higher-priority request interrupt busy lower-priority work.
"""
from __future__ import annotations

import enum
import itertools
from dataclasses import dataclass, field
from typing import FrozenSet, Dict, List, Mapping, Optional, Tuple, Union

from .requirements import attrs_meet

_EPS = 1e-9

# --- generic resource vectors ------------------------------------------------
Res = Mapping[str, float]


def _sub(a: Res, b: Res) -> Dict[str, float]:
    return {k: a.get(k, 0.0) - b.get(k, 0.0) for k in set(a) | set(b)}


def _add(a: Res, b: Res) -> Dict[str, float]:
    return {k: a.get(k, 0.0) + b.get(k, 0.0) for k in set(a) | set(b)}


def _fits(need: Res, avail: Res) -> bool:
    """Does ``need`` fit within ``avail`` on every dimension it touches?"""
    return all(need.get(k, 0.0) <= avail.get(k, 0.0) + _EPS for k in need)


def _magnitude(r: Res) -> float:
    """A scalar size used only for victim tie-breaks (sum across dims)."""
    return sum(max(0.0, v) for v in r.values())


# HOST-SCOPED dimensions. A card's capacity is its own; host RAM is shared by
# every device on the machine, so a unit's `ram_bytes` must fit the HOST pool
# and not one card's budget — two 45 GB units fit two 24 GB cards separately
# and together swap the host. Routing is a fixed set: every dimension not named
# here is device-scoped (yakgrid-engine-units design §3).
HOST_DIMS = frozenset({"ram_bytes"})
# Decimal GB, matching host configuration. A declared load needs activation room.
DEFAULT_DEVICE_RESERVE_BYTES = 2_000_000_000


def _device_dims(r: Res) -> Dict[str, float]:
    return {k: v for k, v in r.items() if k not in HOST_DIMS}


def _host_dims(r: Res) -> Dict[str, float]:
    return {k: v for k, v in r.items() if k in HOST_DIMS}


# --- model ------------------------------------------------------------------
class Residency(enum.IntEnum):
    HARD_PIN = 0
    SOFT_PIN = 1
    UNPINNED = 2


@dataclass(frozen=True)
class Unit:
    """A loadable, shareable resident thing (a model unit). One resident copy
    serves unlimited concurrent leases, so residence — not per-lease packing — is
    what the planner schedules."""
    kind: str
    footprint: Res                                  # weights + PEAK activation headroom
    priority: int = 100                             # lower = more important
    residency: Residency = Residency.UNPINNED
    min_resident: int = 0                           # fleet-wide warm floor (HARD_PIN)
    # Devices where a node that actually SERVES this unit lives. Empty = unknown,
    # which means "anywhere" and is exactly the old behaviour.
    #
    # A device is not a card and not a server: several nodes share one card, and
    # they serve different things. Without this the planner ranked devices purely
    # on free space and picked one whose only tenant was a TTS server — a grant
    # nobody could honour. The request was then forwarded to that neighbour,
    # which answered 404 because it has no such endpoint, and the reply read like
    # the model was missing rather than like it had been sent to the wrong
    # server. Placement has to be to somewhere the unit can actually run.
    servable_on: frozenset = field(default_factory=frozenset)
    # The devices whose serving node MEASURED this unit (its own source is in
    # `MEASURED_SOURCES`). `aggregate_units` folds two peers of one kind into one
    # Unit whose `footprint_source` is a mix ("declared+strata-startup") and so in no
    # `MEASURED_SOURCES`; this keeps where the measurement holds, so the reserve is
    # waived on that card and still charged where only a declaration stands.
    measured_on: frozenset = field(default_factory=frozenset)
    reload_cost: float = 1.0                        # ~seconds to load; tie-break weight
    selector: Mapping[str, str] = field(default_factory=dict)   # device labels required
    min_residency_s: float = 15.0                  # anti-thrash: no preempt this soon after load
    # ...and none within this long of its last served request, whatever the priority
    # (see `_protected`). 0 = only `min_residency_s` (the node default fills it in).
    serve_grace_s: float = 0.0
    restore_debounce_s: float = 20.0               # anti-thrash: wait after pressure before restore
    # Peak-activation VRAM kept FREE on the device while this unit is resident, so
    # its runtime activation never OOMs. `footprint` is resident weights; a unit's
    # *real* peak is weights + activation, and reserving only weights is the OOM
    # (a long align chunk's transient activation) that motivated YakGrid. Reserved
    # for as long as the unit is resident — not merely at load — so a later backfill
    # can't steal the space the unit needs when it next runs. A node MEASURES this
    # live (allocator high-water minus declared weights) and reports it, so the
    # reserve tracks reality. Default {} => reserve == footprint => zero behavior
    # change.
    activation_headroom: Res = field(default_factory=dict)
    # Contention class. Units in the same non-empty group are alternatives for
    # the same sort of work (two LLMs, two TTS engines) and are therefore the
    # units most likely to be demanded in alternation.
    #
    # It does NOT say "spread these". What separates them is DEMAND: see
    # `_contention_cost`. Placing a unit beside a sibling is free when the
    # sibling is never asked for and expensive when the queue is full of it,
    # because that is exactly when the two will evict each other turn after
    # turn. One-LLM-per-GPU is then something the planner arrives at from the
    # workload, not a rule it was told — and when demand stops alternating, it
    # stops paying to keep them apart.
    #
    # Why any of this is the planner's business rather than the operator's: the
    # alternative is pinning each service to a card (CUDA_VISIBLE_DEVICES),
    # which decides placement outside the planner and cannot adapt. Two 15 GB
    # LLMs pinned to one 24 GB card fail forever.
    spread_group: str = ""
    # What this unit IS, for requests that state a REQUIREMENT rather than a
    # name: {"class": "llm", "params_b": 27, "quant": "int4", "ctx": 262144}.
    # Free-form on purpose — the planner never interprets a key, it only
    # compares (see `_unit_satisfies`), so a new axis costs no planner change.
    attributes: Mapping[str, object] = field(default_factory=dict)
    # Where `footprint` came from: "vllm-startup" (the engine's own report),
    # "allocator" / "allocator-resident" (the node's allocator measured the load;
    # see facade._learned_footprint), "declared" (an operator's number, a
    # prior), or "unknown" (the engine
    # became ready but its report did not parse; the footprint is then the
    # device's whole capacity, never 0). Carried so a ledger row and a replay
    # snapshot say how much to trust the number.
    footprint_source: str = "declared"
    # What a NEW load needs to be admitted, when that differs from what the
    # resident unit holds. A vLLM engine sizes its KV pool to the budget it is
    # granted, so its measured `footprint` is as big as its last grant; what it
    # cannot start without is its measured MINIMUM (weights + activation +
    # CUDA graphs + KV for one max-length request). Empty = `footprint`.
    admission_footprint: Res = field(default_factory=dict)
    # WHOLE-DEVICE claim. A unit that takes the card for itself (an engine that
    # sizes its cache to whatever VRAM is free and refuses to start into a busy
    # card) is charged the device's entire capacity, so it is admitted only when
    # every other tenant of that device can leave — and nothing co-places with
    # it afterwards. Evictability, not size, is then the admission question
    # (yakgrid-engine-units spec, "A unit may claim a whole device").
    exclusive_device: bool = False
    # WHICH ENGINE serves this unit ("vllm", "strata", ...) and the revision it
    # was pinned to. Opaque to the planner — never an attribute a request can
    # require — carried so a ledger record can name what was loaded.
    engine: str = ""
    engine_rev: str = ""
    # SOFT keep-warm window (seconds) after the unit's last grant/load. Not a
    # pin: an exclusive-device drain spares a unit inside its window when other
    # idle tenants free enough room, and still evicts it when they cannot.
    keep_warm_s: float = 0.0
    # SPLITTABLE across up to this many devices of ONE host. A unit whose
    # weights exceed any single card (FLUX.2-dev INT8 is ~36 GB) can still be
    # GPU-resident by spreading its layers over several cards; the planner
    # chooses the cards and each one's share, and the node starts the worker on
    # exactly those cards. 1 = never split, the behaviour of every unit before.
    # Choosing cards here, and not in a config file, is the point: a config that
    # names cards (CUDA_VISIBLE_DEVICES, a gateway's device list) decides
    # placement outside the planner, so the second card was never charged and
    # never evictable (YAKGRID.md, the 2026-11 FLUX incidents).
    max_devices: int = 1
    # The smallest share worth putting on one card (its largest unsplittable
    # block plus a CUDA context and workspace). A card with less is not used.
    per_device_min: Res = field(default_factory=dict)
    # MEASURED device footprint per card layout (number of cards it is split over):
    # what the unit held on 1, 2, ... cards. A split pays a margin on every card, so
    # the same unit needs more VRAM in all on two cards than on one; planning every
    # layout with one figure under-grants the split or over-reserves the single card.
    # Empty = `footprint` for every layout (`_admission_need`).
    footprint_by_cards: Mapping[int, Res] = field(default_factory=dict)
    # The unit's `ram_bytes` is a measured RESIDENT peak (no swap): the host broker may
    # then gate a load's commit on the host's available RAM (`HostBroker._commit`).
    host_ram_measured: bool = False


@dataclass(frozen=True)
class Device:
    """A placement target with finite capacity. Generic: a GPU, a CPU pool, an
    NPU, a license server. ``reserved`` is permanent slack (e.g. activation
    headroom that pinning-by-weights alone would ignore — the real cause of the
    OOM that motivated this)."""
    id: str
    host_id: str
    capacity: Res
    reserved: Res = field(default_factory=dict)
    labels: Mapping[str, str] = field(default_factory=dict)
    # --- hosted backends -----------------------------------------------------
    # A hosted device is somebody else's GPU behind an API (Qwen ASR, a vendor
    # STT endpoint). It has NO residency: nothing loads, nothing evicts, nothing
    # idles out, and it can never be a preemption victim. What it does have is a
    # concurrency ceiling and a price, so it is scheduled by lease count rather
    # than by bytes.
    hosted: bool = False
    # Added to every placement option on this device. NEGATIVE prefers it over a
    # warm local replica (cost 0) — that is "hosted is the default, the GPU is
    # for everything else". POSITIVE makes it overflow-only: chosen when a local
    # placement would need a load or a preemption, not before. One knob, both
    # policies, and it is the only thing that has to change to flip them.
    cost_bias: float = 0.0
    # Health gate. A hosted endpoint that is rate-limiting or down is simply not
    # a candidate this cycle, so demand falls back to the GPU with no special
    # case anywhere else in the planner.
    available: bool = True


@dataclass(frozen=True)
class Placement:
    """A unit currently resident on a device."""
    kind: str
    device_id: str
    loaded_at: float = 0.0
    busy: bool = False              # holds >= 1 active (heartbeating) lease right now
    leases: int = 0
    # A load DISPATCHED but not yet serving. It holds the card — the weights are
    # arriving — and it cannot answer a request yet, so it is neither "resident"
    # nor "absent" and both answers are wrong in a different place.
    #
    # Absent was the one the planner believed, and it cost a card: a 21.7 GB
    # model reports not-resident for the minutes it takes to load, so the
    # SOFT_PIN restore saw no copy, started a second one on the other card, and
    # a two-card host ended up holding one model twice with nowhere to put
    # anything else. `loaded_at` is when the load was DISPATCHED, which is what
    # makes anti-thrash protect an in-flight load like any other fresh one.
    loading: bool = False
    # Has it served a request since this load, and when was it last seen busy
    # (`_protected`)? Defaults keep a placement the planner made itself, or one a
    # node reports without them, protected by `min_residency_s` alone.
    served: bool = True
    last_busy_at: float = 0.0
    # Its node can hand its callers over: it honours a unit drain, and another host
    # holds the same unit warm. Only such a unit is asked to `Yield`.
    can_yield: bool = False
    # A unit SPLIT across devices is one placement row per device, each naming
    # the whole span (primary first) and charged only its own `share`. Empty
    # span = a whole unit on one device, charged its footprint, as always.
    span: Tuple[str, ...] = ()
    share: Res = field(default_factory=dict)
    # What a split load still ARRIVING may take on this card: its card's entry in
    # `Load.budgets`, the grant a split worker sizes itself to. The broker's
    # reservation ledger holds it until the unit is resident, when the charge
    # becomes what the unit occupies (its share). A single-card load reserves its
    # footprint, as before.
    # A worker sizes itself to its grant, so charging only the footprint while it
    # loads left the difference looking free (FLUX depth: granted 15.77 GB on a
    # card where its share was 14.23 GB).
    reserved: Res = field(default_factory=dict)
    # Requests waiting for this unit at its node (its queue, plus in flight). A
    # unit with work queued serves it before the card switches (`_protected`).
    queued: int = 0


@dataclass(frozen=True)
class Request:
    """A pending demand for a unit to be resident & granted (a lease request)."""
    id: str
    kind: str
    owner: str = "anon"
    created_at: float = 0.0
    priority: Optional[int] = None              # default: the unit's priority
    selector: Mapping[str, str] = field(default_factory=dict)
    locality_host: Optional[str] = None         # where the input lives (placement pref)
    # How long this request may still wait for room. A protected load stands
    # aside for it only when the protection would outlast this (`_protected`).
    wait_budget_s: Optional[float] = None
    # True when `owner` was ASSERTED by a caller a fronting engine trusts (the
    # engine's inbound `X-YakGrid-Owner` header), False when the engine admits
    # under its own identity because the caller named nobody. Travels with the
    # Request so the Grant record can mark the fact; defaulted so every
    # existing constructor is unchanged.
    owner_asserted: bool = False
    # A REQUIREMENT instead of (or alongside) a kind: "any llm of at least 20B".
    #   requires={"class": "llm", "params_b>=": 20}
    # Keys are unit attributes, optionally suffixed with a comparison
    # (`>=`, `>`, `<=`, `<`, `!=`); bare means equality. When set and `kind` is
    # empty, the planner resolves the kind itself — which is what lets a queue
    # of mixed work reshuffle VRAM instead of a caller naming the model and
    # hoping it is the one that fits.
    requires: Mapping[str, object] = field(default_factory=dict)
    # Kinds `requires` may not resolve to now: an operator has drained them (drains.py).
    # A named `kind` is refused before it is planned, so this does not apply to one.
    exclude_kinds: FrozenSet[str] = frozenset()


@dataclass(frozen=True)
class WorldState:
    devices: Tuple[Device, ...]
    units: Mapping[str, Unit]
    placements: Tuple[Placement, ...] = ()
    requests: Tuple[Request, ...] = ()
    now: float = 0.0
    # kind -> epoch when it was last evicted under pressure (for SOFT_PIN restore debounce)
    last_evicted_at: Mapping[str, float] = field(default_factory=dict)
    # kind -> demand for it: queued jobs plus a decayed count of recent ones.
    # This is what makes residency a consequence of the WORKLOAD rather than of
    # configuration. `requests` is only what is admissible right now; a batch of
    # a thousand queued title jobs and a thousand judge jobs is the fact that
    # decides whether two LLMs should share a card, and it is not visible in the
    # in-flight request list. The broker fills this from the queue it already
    # has. Absent (the default) it is zero for every kind and the planner
    # behaves exactly as it did before.
    demand: Mapping[str, float] = field(default_factory=dict)
    # device_id -> MEASURED free resource vector (e.g. {"vram_bytes": ...}) read live
    # off the device this cycle. When present, the planner reconciles it against the
    # static budget and uses the TIGHTER of the two — so placement tracks real free
    # memory (external processes, footprint drift, activation spikes the static
    # footprints miss) instead of pure footprint bookkeeping.
    measured_free: Mapping[str, Res] = field(default_factory=dict)
    # host_id -> FREE host-scoped capacity (e.g. {"ram_bytes": ...}), measured
    # on that host and shared by every device on it. A host absent from this
    # map is UNMEASURED, which is not "empty": a unit carrying a host-scoped
    # dimension is refused there (`host memory unmeasured`) and units without
    # one place exactly as before. The figure already has the reserve
    # subtracted (see `host_reserve`) and already reflects what resident units
    # currently hold; the planner adjusts it by what THIS cycle loads/evicts.
    hosts: Mapping[str, Res] = field(default_factory=dict)
    # host_id -> the reserve subtracted from `hosts`, kept for the placement
    # record only (the planner never spends it twice). Absent = unmeasured.
    host_reserve: Mapping[str, Res] = field(default_factory=dict)
    # device_id -> active broker-owned lease state. Draining and other owners'
    # exclusive leases make the device unavailable to ordinary placement.
    device_leases: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    # device_id -> memory the broker's reservation ledger holds on the card for
    # something the plan does not place: an eviction dispatched but not yet seen
    # released, and a foreign tenant remembered while the card is unmeasured.
    # Never free; the measured reading reconciles it (`_World.foreign`).
    held: Mapping[str, Res] = field(default_factory=dict)
    # kind -> seconds its last loads took, measured by the broker (dispatch to
    # resident). What an eviction would cost the request it is made for: a
    # request that cannot be served within its budget even after the eviction
    # gains nothing from it (`_protected`). Absent = unknown, treated as 0.
    load_s: Mapping[str, float] = field(default_factory=dict)


# --- actions ----------------------------------------------------------------
@dataclass(frozen=True)
class Load:
    kind: str
    device_id: str
    reason: str = ""
    # WHOSE REQUEST brought this load about — the owner of the `Request` whose
    # planning produced it ("pressure" for a rule-0 shed, "hard-pin floor" for
    # a pin restore). The ledger names this next to the record, so a reload
    # is explained from the ledger alone: who needed the room, who brought it
    # back. Empty only for actions older than the field.
    caused_by: str = ""
    # What this load may occupy: the device's free resources when it was
    # decided, after this cycle's evictions. `hostbroker` forwards it to the
    # node with the warm call so the engine sizes itself to it. Without it a load
    # that is dispatched by the plan (rather than by a request's /admit) fell back
    # to the unit's configured fraction of the WHOLE card, which cannot see the
    # other tenants: llm_general asked 0.96 of a card with 21.2 of 23.6 GiB free
    # and vLLM refused to start (2026-10-19).
    budget: Dict[str, float] = field(default_factory=dict)
    # A split unit (`Unit.max_devices` > 1): every device it spans, primary
    # (= `device_id`) first, what it is charged on each, and what it may use on
    # each. The node starts its worker on exactly these devices. Empty for a
    # unit on one device.
    devices: Tuple[str, ...] = ()
    shares: Mapping[str, Res] = field(default_factory=dict)
    budgets: Mapping[str, Res] = field(default_factory=dict)


@dataclass(frozen=True)
class Evict:
    kind: str
    device_id: str
    reason: str = ""
    # WHOSE REQUEST needed the room — same field, same contract as Load. The
    # 27B reload thrash of 2026-09-19 was diagnosed from journal timestamps
    # because the ledger could not say who needed the room; this is the fix.
    caused_by: str = ""
    # Every device a split unit's eviction frees (primary first); empty for a
    # unit on one device.
    devices: Tuple[str, ...] = ()


@dataclass(frozen=True)
class Grant:
    request_id: str
    kind: str
    device_id: str
    # Who is charged for this grant. Not derivable from `request_id` (an id
    # is not an identity), and the fact a retrospective needs: two apps, one
    # unit, two owners — the ledger must be able to say which owner each
    # Grant served. Filled from the Request; empty for actions built by hand.
    owner: str = ""
    # True when the owner arrived ASSERTED by a caller the engine trusts
    # (the `X-YakGrid-Owner` header), False when the engine charged the
    # request to its own identity. The distinction is the difference between
    # "attune spent capacity" and "yakgrid-llm spent capacity on attune's
    # behalf without being told who was asking".
    owner_asserted: bool = False
    # What the unit may actually USE on that device, after this cycle's
    # evictions. The planner is the only party that knows it: the node knows its
    # own units, the operator knows a fraction of a card, and neither can see
    # what the planner just freed. Handing it over is what stops a unit being
    # hand-sized in a config file to squeeze into whatever a particular card
    # happened to have left — which is placement decided by an operator again,
    # in a different disguise. Empty when the planner did not compute one.
    budget: Mapping[str, float] = field(default_factory=dict)
    # Why this grant landed here. Every other action already carried one; a
    # grant did not, so the ledger could record WHAT was admitted and never why
    # — which is the half a retrospective actually needs (see
    # `_plans/decision-ledger.md` §4.1). Defaulted, so no existing constructor
    # breaks.
    reason: str = ""
    # The host-pool arithmetic behind a placement that carries host-scoped
    # resources (`ram_bytes`): what it needs, what the host had free, and the
    # reserve already subtracted from that figure. Empty for units with no
    # host-scoped footprint, whose records are byte-for-byte what they were.
    host_pool: Mapping[str, object] = field(default_factory=dict)
    # A split unit's devices (primary = `device_id` first) and what it may use
    # on each. Empty for a unit on one device.
    devices: Tuple[str, ...] = ()
    budgets: Mapping[str, Res] = field(default_factory=dict)
    shares: Mapping[str, Res] = field(default_factory=dict)


@dataclass(frozen=True)
class Defer:
    request_id: str
    reason: str = ""


@dataclass(frozen=True)
class Yield:
    """Ask a busy unit to finish what it has admitted and take nothing new, because
    ``request_id`` (deferred by the same plan) has waited its turn for the room.
    The broker holds a unit drain for that request; the eviction itself comes from a
    later plan, once the unit is idle."""
    request_id: str
    kind: str
    device_id: str
    reason: str = ""


Action = Union[Load, Evict, Grant, Defer, Yield]


@dataclass(frozen=True)
class Plan:
    actions: Tuple[Action, ...]

    def of(self, cls) -> List[Action]:
        return [a for a in self.actions if isinstance(a, cls)]

    def summary(self) -> str:
        parts = []
        for a in self.actions:
            if isinstance(a, Load):
                parts.append(f"load {a.kind}@{a.device_id}")
            elif isinstance(a, Evict):
                parts.append(f"evict {a.kind}@{a.device_id}")
            elif isinstance(a, Grant):
                parts.append(f"grant {a.request_id}->{a.kind}@{a.device_id}"
                             + (f" ({a.reason})" if a.reason else ""))
            elif isinstance(a, Defer):
                parts.append(f"defer {a.request_id} ({a.reason})")
            elif isinstance(a, Yield):
                parts.append(f"yield {a.kind}@{a.device_id} ({a.reason})")
        return "; ".join(parts)


@dataclass(frozen=True)
class PlannerPolicy:
    aging_interval_s: float = 30.0      # every interval waited, effective priority improves...
    aging_step: int = 5                 # ...by this many points (lower = more important)
    max_aging_boost: int = 80           # cap so aging can't invert HARD/UNPINNED tiers entirely
    allow_busy_preemption: bool = False # interrupt busy lower-priority work for a higher req?
    # A load that has not served yet is protected at most this long (its requester
    # may have gone away); see `_protected`.
    unserved_protect_s: float = 600.0
    locality_penalty: float = 2.0       # cost added when placing off the data's host
    # Scales the expected cost of future thrash between same-class units sharing
    # a device (see `_contention_cost`). The cost itself comes from the
    # WORKLOAD — a sibling's reload cost times how much demand is queued and
    # recently seen for it — so this is a weight on a measured quantity, not a
    # fixed penalty standing in for one.
    contention_weight: float = 1.0
    # Added per EXTRA device when a unit is split, so one card wins whenever one
    # card fits: a split pays cross-card transfers on every step.
    span_penalty: float = 1.0
    # A unit with requests queued for it serves them before the card switches,
    # for at most this long after it loaded: one swap per batch, not one per
    # request (`_protected`).
    batch_window_s: float = 300.0
    # How long a request waits before a busy unit it outranks must step aside even though
    # no other host holds that unit warm (`_yields_for`).
    yield_alone_after_s: float = 60.0


# --- the planner ------------------------------------------------------------
class _World:
    """Mutable working copy the greedy planner mutates as it commits decisions."""

    def __init__(self, w: WorldState):
        self.w = w
        # The wait budget of the request being placed right now (`_protected`).
        self.req_budget: Optional[float] = None
        # When the request being placed began waiting (`_protected`).
        self.req_since: Optional[float] = None
        # Planning what a request could have if units that can yield did (`_yields_for`).
        self.yielding = False
        self.yield_alone = False
        self.devices = {d.id: d for d in w.devices}
        # device_id -> {kind: Placement}
        self.resident: Dict[str, Dict[str, Placement]] = {d.id: {} for d in w.devices}
        for p in w.placements:
            if p.device_id in self.resident:
                self.resident[p.device_id][p.kind] = p
        self.actions: List[Action] = []
        # Footprint sum resident PER DEVICE at snapshot time. A measured-free reading
        # corresponds to THIS resident set; as the planner loads/evicts this cycle,
        # real free shifts by the delta — so we adjust measured_free by it (below).
        self._used_at_snapshot: Dict[str, Dict[str, float]] = {d.id: {} for d in w.devices}
        for p in w.placements:
            if p.device_id in self._used_at_snapshot:
                self._used_at_snapshot[p.device_id] = _add(
                    self._used_at_snapshot[p.device_id], _device_dims(self.charge(p)))
        # Host-scoped claims at snapshot time, for the same delta arithmetic one
        # level up (a host's free RAM is one pool behind several cards).
        self._host_used_at_snapshot: Dict[str, Dict[str, float]] = {}
        for p in w.placements:
            hid = self.devices[p.device_id].host_id if p.device_id in self.devices else None
            if hid is not None and self._holds_host_share(p):
                self._host_used_at_snapshot[hid] = _add(
                    self._host_used_at_snapshot.get(hid, {}),
                    {k: v for k, v in w.units[p.kind].footprint.items() if k in HOST_DIMS})

    def charge(self, p: Placement) -> Res:
        """What placement ``p`` occupies on its device: its own `share` when it
        is one card of a split unit (never the whole footprint, or a 36 GB unit
        split over two cards would read as 36 GB on each and fill both), and
        otherwise what `_charged` says."""
        base = dict(p.share) if p.span else self._charged(self.w.units[p.kind], p.device_id)
        if p.reserved:
            # Arriving (dispatched this plan or in flight): held at its reservation,
            # the grant it may grow to, until it is resident.
            for k, v in _device_dims(p.reserved).items():
                base[k] = max(base.get(k, 0.0), float(v))
        return base

    @staticmethod
    def _holds_host_share(p: Placement) -> bool:
        """Host RAM is one pool per machine: a split unit's `ram_bytes` are
        counted on its primary row only."""
        return not p.span or p.device_id == p.span[0]

    def _charged(self, unit: Unit, device_id: str) -> Res:
        """What ``unit`` occupies on ``device_id``.

        Its footprint — except an exclusive unit, which is charged the device's
        ENTIRE capacity on every device dimension (its host-scoped needs stay
        its own: host RAM is not multiplied by taking a card). Charging the
        whole card is what keeps anything else from fitting beside it after it
        is admitted, and what an eviction of it gives back.
        """
        fp = dict(unit.footprint)
        if not unit.exclusive_device:
            # A one-card resident is charged what a node MEASURED it holding on one card
            # when there is a figure, the same number `_admission_need` admitted it on.
            # Charged its declaration instead, a 0.46 GB OCR unit read as 3.22 GB the
            # moment it was resident: xc-tower-ubuntu 2026-12-05, admitted beside the
            # critic (flash_next) on 1.03 GB measured free, then step 0 found the card
            # 1.07 GB over budget and shed the critic five seconds later.
            by = (unit.footprint_by_cards or {}).get(1)
            if by:
                fp = {**_host_dims(fp), **_device_dims(by)}
            return fp
        out = dict(fp)
        for k, v in self.devices[device_id].capacity.items():
            out[k] = max(out.get(k, 0.0), float(v))
        return out

    def _host_of(self, device_id: str) -> "str | None":
        d = self.devices.get(device_id)
        return d.host_id if d is not None else None

    def used(self, device_id: str) -> Dict[str, float]:
        """Device-scoped occupancy of ``device_id`` (host dims stay in `host_used`,
        one pool per host rather than one per card)."""
        u: Dict[str, float] = {}
        for p in self.resident[device_id].values():
            u = _add(u, _device_dims(self.charge(p)))
        return u

    def host_used(self, host_id: str) -> Dict[str, float]:
        """Host-scoped claims of every present unit on this host, summed."""
        u: Dict[str, float] = {}
        for did, per_kind in self.resident.items():
            if self._host_of(did) != host_id:
                continue
            for p in per_kind.values():
                if not self._holds_host_share(p):
                    continue
                u = _add(u, {k: v for k, v in self.w.units[p.kind].footprint.items()
                             if k in HOST_DIMS})
        return u

    def host_free(self, host_id: str) -> Dict[str, float]:
        """Free host-scoped capacity, or {} when this host is UNMEASURED.

        The measurement already reflects what resident units hold and already
        has the reserve subtracted; it is adjusted by what this cycle has
        loaded or evicted since the snapshot (same delta arithmetic as
        `measured_free`), so an eviction here frees RAM and a load spends it.
        Absence is not infinity: a unit with `ram_bytes` simply does not fit
        against {} and is refused `host memory unmeasured`.
        """
        meas = self.w.hosts.get(host_id)
        if meas is None:
            return {}
        delta = _sub(self.host_used(host_id),
                     self._host_used_at_snapshot.get(host_id, {}))
        return {k: v for k, v in _sub(meas, delta).items() if k in HOST_DIMS}

    def _resident_headroom(self, device_id: str) -> Dict[str, float]:
        """Peak-activation VRAM kept FREE on the device for as long as each unit is
        resident, so a unit's runtime activation never OOMs (the align-chunk spike
        that motivated YakGrid). Summed across resident units — conservative for
        units in separate processes that can peak concurrently; over-reserves (never
        under-reserves) when a single executor serializes them. Released on evict."""
        h: Dict[str, float] = {}
        for p in self.resident[device_id].values():
            hr = self.w.units[p.kind].activation_headroom
            if hr:
                h = _add(h, hr)
        return h

    def reserve(self, device_id: str, for_unit: Optional[Unit] = None) -> Dict[str, float]:
        """The device's permanent slack, CHARGED ONLY WHERE IT HAS A JOB.

        `Device.reserved` exists to cover activation memory that declared,
        weights-only footprints leave out. A footprint the engine measured
        already contains its activation, so charging the reserve on top counts
        it twice. On node-a (2026-09-28) that made the measured 27B
        unplaceable on the very card it runs on: 25.30e9 B minus a 2 GB reserve
        is less than its 24.6e9 B minimum. And because step 0 sheds any device
        whose `free` goes negative, charging it to a RESIDENT measured unit
        would evict it outright.

        So the reserve is waived when every unit in play (the residents, plus
        the one being placed) has a measured footprint: an engine's own report
        (`MEASURED_SOURCES`) or a figure a node measured for a card layout
        (`footprint_by_cards`, the peak of real loads). A declared unit brings
        it back, but never more than the declared footprints in play: their
        unmodelled activation is taken as at most their weights again. On
        xc-tower-ubuntu (2026-12-04) the whole 2 GB reserve, brought back by a
        0.6 GB Real-ESRGAN unit, evicted a measured 21.9 GiB flash_next from a
        card that had 1.44 GB measured free; the upscaler then held 0.36 GB."""
        d = self.devices[device_id]
        units = [self.w.units[k] for k in self.resident[device_id]]
        if for_unit is not None and for_unit.kind not in self.resident[device_id]:
            units.append(for_unit)
        # A resident is measured for the layout it occupies (its span), the newcomer
        # for one card (a split is planned against per-card budgets elsewhere).
        declared = [u for u in units
                    if not _measured(u, len(self.span_of(u.kind, device_id)) or 1, device_id)]
        if units and not declared:
            return {}
        if not units:
            return dict(d.reserved)
        cap: Dict[str, float] = {}
        for u in declared:
            cap = _add(cap, _device_dims(u.footprint))
        return {k: min(v, cap.get(k, 0.0)) for k, v in d.reserved.items()}

    def free(self, device_id: str, for_unit: Optional[Unit] = None) -> Dict[str, float]:
        """Free capacity on the device AND on its host pool. Pass `for_unit` when
        asking whether THAT unit fits: the reserve depends on who would be
        resident (see `reserve`). Host-scoped dimensions ride along from
        `host_free`, so one `_fits` call answers both questions and an eviction
        gives its `ram_bytes` back to the pool it came from."""
        d = self.devices[device_id]
        if self.w.device_leases.get(device_id, {}).get("state") in {
                "draining", "exclusive", "expired_draining"}:
            budget = {k: 0.0 for k in d.capacity}
            budget.update(self.host_free(d.host_id))
            return budget
        if any(self.w.units[k].exclusive_device for k in self.resident[device_id]):
            # An exclusive tenant OWNS the device: nothing on it is free, and the
            # reserve/headroom that protects co-tenants has nobody left to
            # protect. Zero, never negative — a resident must not read as
            # over-budget pressure and shed itself.
            budget = {k: 0.0 for k in d.capacity}
        else:
            reserved = self.reserve(device_id, for_unit)
            # Reserve resident units' measured peak-activation on top of the static
            # `reserved` slack, so admitting/backfilling another unit can't consume the
            # space a resident unit needs when it next runs (prevents runtime OOM, not
            # just load-time). Zero when no unit declares headroom => unchanged.
            hdrm = self._resident_headroom(device_id)
            # THE LEDGER: capacity less the reserve, what placed units hold (an
            # arriving load at its reservation), their activation headroom, what
            # the broker's ledger holds outside the plan (an eviction not yet
            # released), and the foreign tenant the measured reading reveals.
            # Measured free never ADDS room; it only finds memory the ledger does
            # not explain. This can go NEGATIVE when reality is worse than the
            # ledger — step 0 of plan() sheds to relieve that.
            budget = _sub(_sub(_sub(_sub(_sub(
                d.capacity, reserved), self.used(device_id)), hdrm),
                self.held(device_id)), self.foreign(device_id))
        # Host-scoped dimensions are shared by every device on the host, so they
        # are fitted against the host pool here and evictions return them there
        # (the victim's footprint is added back in `_victims_to_free`).
        out = dict(budget)
        out.update(self.host_free(d.host_id))
        return out

    def is_resident(self, kind: str, device_id: Optional[str] = None) -> bool:
        """Can this unit SERVE, here or anywhere? A loading copy cannot."""
        if device_id is not None:
            p = self.resident[device_id].get(kind)
            return p is not None and not p.loading
        return any(not p.loading for r in self.resident.values()
                   for k, p in r.items() if k == kind)

    def is_loading(self, kind: str, device_id: Optional[str] = None) -> bool:
        """Is a copy on its way — dispatched, holding the card, not yet serving?"""
        if device_id is not None:
            p = self.resident[device_id].get(kind)
            return p is not None and p.loading
        return any(p.loading for r in self.resident.values()
                   for k, p in r.items() if k == kind)

    def is_present(self, kind: str, device_id: Optional[str] = None) -> bool:
        """Does a copy EXIST OR IS ONE COMING? The question residency policy has
        to ask before placing another: a second copy of a unit already arriving
        wastes a whole card and serves nothing the first will not."""
        if device_id is not None:
            return kind in self.resident[device_id]
        return any(kind in r for r in self.resident.values())

    def replicas(self, kind: str) -> int:
        """Copies that exist or are arriving — see `is_present`. Counting only
        the ones that can serve makes a pin floor re-load an in-flight replica
        on every planning cycle until it finishes."""
        return sum(1 for r in self.resident.values()
                   if kind in r and self._holds_host_share(r[kind]))

    def span_of(self, kind: str, device_id: str) -> Tuple[str, ...]:
        """The devices of the split copy of ``kind`` on ``device_id``, or ()."""
        p = self.resident.get(device_id, {}).get(kind)
        return p.span if p is not None else ()

    def load_span(self, kind: str, devices: Tuple[str, ...], shares: Mapping[str, Res],
                  budgets: Mapping[str, Res], reason: str, caused_by: str = "") -> None:
        """Load a split unit: one row per device, each charged its share."""
        for d in devices:
            self.resident[d][kind] = Placement(kind=kind, device_id=d, loaded_at=self.w.now,
                                               span=tuple(devices), share=dict(shares[d]),
                                               reserved=_device_dims(budgets[d]))
        self.actions.append(Load(kind=kind, device_id=devices[0], reason=reason,
                                 caused_by=caused_by, budget=dict(budgets[devices[0]]),
                                 devices=tuple(devices),
                                 shares={d: dict(shares[d]) for d in devices},
                                 budgets={d: dict(budgets[d]) for d in devices}))

    def load(self, kind: str, device_id: str, reason: str,
             caused_by: str = "") -> None:
        # Sized BEFORE the unit is charged to the device, so its own footprint
        # is not subtracted from the room it is being given.
        budget = self._launch_budget(kind, device_id)
        self.resident[device_id][kind] = Placement(kind=kind, device_id=device_id,
                                                    loaded_at=self.w.now)
        self.actions.append(Load(kind=kind, device_id=device_id, reason=reason,
                                 caused_by=caused_by, budget=budget))

    def held(self, device_id: str) -> Dict[str, float]:
        """What the broker's reservation ledger holds on the card outside the plan
        (`WorldState.held`)."""
        return dict((self.w.held or {}).get(device_id) or {})

    def foreign(self, device_id: str) -> Dict[str, float]:
        """Device memory MEASURED as held by nothing the ledger explains: capacity
        less the measured free reading less what the snapshot's placements hold
        and what the ledger holds outside them (the reading and the snapshot
        describe the same moment, so this cycle's own loads and evictions do not
        change it). Empty when unmeasured."""
        meas = self.w.measured_free.get(device_id) if self.w.measured_free else None
        if not meas:
            return {}
        cap = self.devices[device_id].capacity
        held = _add(self._used_at_snapshot.get(device_id, {}), self.held(device_id))
        return {k: max(0.0, cap[k] - v - held.get(k, 0.0))
                for k, v in meas.items() if k in cap}

    def _launch_budget(self, kind: str, device_id: str) -> Dict[str, float]:
        unit = self.w.units.get(kind)
        if unit is not None and unit.exclusive_device:
            # The whole device (see `grant`).
            budget = dict(self.devices[device_id].capacity)
            budget.update(self.host_free(self._host_of(device_id) or ""))
            return budget
        return dict(self.free(device_id, unit))

    def evict(self, kind: str, device_id: str, reason: str,
              caused_by: str = "") -> None:
        # A split unit leaves every card at once: it is one process.
        span = self.span_of(kind, device_id)
        for d in span or (device_id,):
            self.resident.get(d, {}).pop(kind, None)
        self.actions.append(Evict(kind=kind, device_id=span[0] if span else device_id,
                                  reason=reason, caused_by=caused_by, devices=span))

    def grant(self, req: Request, device_id: str, reason: str = "",
              budget: Optional[Res] = None, devices: Tuple[str, ...] = (),
              budgets: Optional[Mapping[str, Res]] = None,
              shares: Optional[Mapping[str, Res]] = None) -> None:
        unit = self.w.units.get(req.kind)
        if budget is None:
            budget = self.free(device_id)
        if unit is not None and unit.exclusive_device:
            # The grant is the WHOLE DEVICE: an engine that sizes itself to what
            # is free must be told "all of it", not the zeros a charged
            # exclusive tenant leaves behind it.
            budget = dict(self.devices[device_id].capacity)
            budget.update(self.host_free(self._host_of(device_id) or ""))
        self.actions.append(Grant(request_id=req.id, kind=req.kind,
                                  device_id=device_id, reason=reason,
                                  budget=dict(budget or {}),
                                  host_pool=self._host_pool_record(device_id, unit),
                                  owner=req.owner,
                                  owner_asserted=req.owner_asserted,
                                  devices=tuple(devices),
                                  budgets={d: dict(b) for d, b in (budgets or {}).items()},
                                  shares={d: dict(b) for d, b in (shares or {}).items()}))

    def _host_pool_record(self, device_id: str, unit: "Optional[Unit]") -> Dict[str, object]:
        """`{need, free, reserve}` of the host pool behind a placement, for the
        ledger. Empty for a unit with no host-scoped footprint — its record is
        byte-for-byte what it was."""
        if unit is None:
            return {}
        need = _host_dims(self._charged(unit, device_id))
        if not need:
            return {}
        host_id = self._host_of(device_id) or ""
        return {"need": dict(need),
                "free": dict(self.host_free(host_id)),
                "reserve": dict(self.w.host_reserve.get(host_id, {}))}

    def defer(self, req: Request, reason: str) -> None:
        self.actions.append(Defer(request_id=req.id, reason=reason))


def _unit_satisfies(u: Unit, requires: Mapping[str, object]) -> bool:
    """Does this unit meet every stated requirement? The evaluator is
    `livestack_node.requirements.attrs_meet` (comparison suffixes, lists,
    `{"not": ..}`; an undeclared attribute is not met)."""
    return attrs_meet(u.attributes, requires)


# SPECIALIST-ONLY ATTRIBUTES. A unit declaring one (e.g. `ocr: true`) serves
# work that generic demand can never imply — nothing derives `ocr` from a
# request, and no generic consumer states it — so the ONLY way such a unit ever
# gets selected is a requirement that happened to match on a shared attribute
# like `class: llm`. That selection is pure harm: it stops a real LLM unit to
# load a specialist model that answers language work badly. Measured on
# node-a 2026-09-19: a generic {class: llm} request was placed on
# `ocr_ovis2`, which stopped the resident 27B to do it. Naming the unit still
# works — an explicit choice never passes through candidate selection.
# `depth_guide`: a depth-ControlNet image unit needs a control image and whole-
# device leases; generic image demand ({"params_b>=": 20}) matching it on
# `class`/`params_b` would place a 32B FLUX.2 run holding both GPUs for ~25 min
# where a Qwen text-to-image was meant.
# `inpaint`: an image unit that repaints a masked area of a supplied image; only demand that sends an image and a mask
# (the contract derives `inpaint` from them) is inpainting work.
# `upscale`: a fidelity upscaler (Real-ESRGAN) that enlarges a supplied image; only demand that sends an init image
# and a scale (the contract derives `upscale` from them) is upscale work. Generic `class=imagegen` generation demand
# would otherwise be able to land on a unit that cannot generate at all.
# A unit may hold several specialist capabilities (FLUX.2 Fun Union does depth guidance and inpainting with one
# controller): demand naming ANY of them may use it, demand naming none may not.
# `trial`: a unit under evaluation (a new model) answers only demand that names it,
# so being resident never makes it the answer to production callers.
_SPECIALIST_ONLY_ATTRS = ("ocr", "depth_guide", "inpaint", "upscale", "trial")


def _specialist_only(u: Unit, requires: Mapping[str, object]) -> bool:
    """Unit declares specialist capabilities and the requirement names none of them."""
    def declared(val) -> bool:
        return val is True or (isinstance(val, str) and val.strip().lower() in ("true", "1", "yes"))
    attrs = u.attributes or {}
    held = [attr for attr in _SPECIALIST_ONLY_ATTRS if declared(attrs.get(attr))]
    if not held or any(attr in requires for attr in held):
        return False
    # An image specialist that also paints from a prompt alone (`unguided`, e.g. FLUX.2 Fun Union) serves a
    # request that pins its exact model: that is a choice of this model, not generic image demand matching it
    # on `class` or `params_b`.
    return not (declared(attrs.get("unguided")) and set(held) <= {"depth_guide", "inpaint"}
                and "model" in requires and requires.get("model") == attrs.get("model"))


def candidate_kinds(world: WorldState, req: Request) -> List[str]:
    """Kinds this request could be served by, best first.

    A named `kind` is honoured as-is — naming a unit still means that unit. With
    only `requires`, every unit meeting it is a candidate, ordered so the
    planner tries the cheapest outcome first: already resident, then smaller
    footprint, then cheaper to load. That ordering is what makes a mixed queue
    settle instead of thrashing — a request for "an llm >= 20B" is served by the
    20B already on a card rather than loading a 27B beside it.
    """
    if req.kind:
        return [req.kind]
    if not req.requires:
        return []
    resident = {p.kind for p in world.placements}
    fits = [k for k, u in world.units.items()
            if k not in req.exclude_kinds
            and _unit_satisfies(u, req.requires)
            and not _specialist_only(u, req.requires)]
    return sorted(fits, key=lambda k: (k not in resident,
                                       _magnitude(world.units[k].footprint),
                                       world.units[k].reload_cost, k))


def _hosted_has_room(world: "_World", d: Device) -> bool:
    """A hosted backend admits while its concurrent leases are under capacity.

    Local devices schedule RESIDENCE (one resident copy serves unlimited leases);
    a hosted backend has no residence to schedule, so its scarce resource is
    in-flight requests. An absent ``concurrency`` capacity means unmetered.
    """
    limit = d.capacity.get("concurrency")
    if limit is None:
        return True
    live = sum(p.leases for p in world.w.placements if p.device_id == d.id)
    return live < limit


def _device_matches(d: Device, selector: Mapping[str, str]) -> bool:
    return all(d.id == v if k == "device_id" else d.labels.get(k) == v
               for k, v in selector.items())


def _can_serve(unit: Unit, d: Device) -> bool:
    """Does a node that serves this unit live on this device? Unknown => yes,
    so a peer that reports no device placement constrains nothing."""
    return not unit.servable_on or d.id in unit.servable_on


# Footprint sources whose activation memory is MEASURED, so the device reserve
# would cover it twice. See `_World.reserve`. "vllm-startup" / "strata-startup":
# the ENGINE's own report (whatever the engine is called), activation inside
# `footprint`. "allocator": the node measured both
# what the load left resident (`footprint`) and the op's peak over that
# (`activation_headroom`, reserved separately while resident and at admission).
# "allocator-resident" — resident measured, no op yet — is NOT here: its
# activation is still unmodelled, so the reserve still covers it.
MEASURED_SOURCES = frozenset({"vllm-startup", "strata-startup", "allocator"})


def _measured(unit: Unit, cards: int = 1, device_id: Optional[str] = None) -> bool:
    """Is the unit's figure for this layout measured, activation included? An engine's
    own report, a node's measured figure for ``cards`` cards (`footprint_by_cards`), or,
    on ``device_id``, the report of the node serving it there (`Unit.measured_on`)."""
    return (unit.footprint_source in MEASURED_SOURCES
            or bool((unit.footprint_by_cards or {}).get(cards))
            or (device_id is not None and device_id in unit.measured_on))


def _admission_need(unit: Unit, cards: Optional[int] = None) -> Res:
    """VRAM a device must have free to safely ADMIT/place a new load of ``unit``:
    resident weights (``footprint``) plus its transient peak-activation
    ``activation_headroom``. Only the admission/preemption fit checks use this;
    steady-state residence accounting (``_World.used``) still charges ``footprint``
    alone, so headroom prevents an OOM grant without permanently inflating the
    resident memory model. Default (no headroom) => ``footprint`` unchanged.

    ``cards``: the layout being planned; a figure measured for it replaces the
    footprint's device dimensions (`Unit.footprint_by_cards`)."""
    by = (unit.footprint_by_cards or {}).get(cards) if cards else None
    if by:
        return {**_host_dims(unit.footprint), **_device_dims(by)}
    if unit.admission_footprint:
        return unit.admission_footprint         # measured: activation already inside
    if not unit.activation_headroom:
        return unit.footprint
    return _add(unit.footprint, unit.activation_headroom)


def _eff_priority(req: Request, unit: Unit, now: float, pol: PlannerPolicy) -> int:
    base = req.priority if req.priority is not None else unit.priority
    waited = max(0.0, now - req.created_at)
    boost = min(pol.max_aging_boost, int(waited / pol.aging_interval_s) * pol.aging_step)
    return base - boost  # lower = more important


def _yields_at_equal_priority(_world: _World, p: Placement, u: Unit,
                              _requester_kind: str) -> bool:
    """May an EQUAL-priority resident be preempted?

    Only when it is UNPINNED and idle. Two units of
    the same class and priority — two LLMs on one card — could otherwise never
    displace each other, so a model nobody wants keeps the card from one that is
    being demanded right now, and the only way through was to evict by hand.
    That external evict is a race: anything can re-warm the unit in the seconds
    before the new one is placed, and the load then starts against a card that
    is no longer free (observed 2026-09-07, three seconds apart).

    Reaching this function already means the planner is handling a live request.
    Historical demand must not veto that request: a high-volume model otherwise
    starves a lower-volume peer even after becoming idle. This happened when a
    title model's accumulated demand prevented the embedding model from ever
    taking their shared card, and then in reverse after embedding was loaded.
    The unit's minimum-residency window is the anti-thrash guard between swaps.

    A busy or leased unit is never a victim here, so this cannot preempt work in
    flight — it only lets a card go to whoever is actually using it.
    """
    if u.residency != Residency.UNPINNED or p.busy or p.leases > 0:
        return False
    return True


def _protection(world: "_World", p: Placement, u: Unit,
                pol: "Optional[PlannerPolicy]" = None, requester_kind: str = "") -> Optional[str]:
    """Why resident ``p`` is shielded from eviction right now, whatever the priority,
    or None. The reason names what holds it (a deferral says it to the caller).

    The cost of an eviction is the work it throws away plus the reload, weighed
    against the deadline (wait budget) of the request it is made for. In seconds:

    * Work in progress is never thrown away for an impatient request: a load still
      ARRIVING (only `unserved_protect_s` ends it), and a unit with requests QUEUED
      for it, which serves them before the card switches, for at most
      `batch_window_s` after it loaded (one swap per batch, not one per request).
    * Otherwise a load is protected for its `min_residency_s`; until it has SERVED
      (at most `unserved_protect_s`); and for `serve_grace_s` after it was last busy.
    * An idle unit stays at least as long as its measured reload takes
      (`WorldState.load_s`) after it was last busy: evicting it sooner risks paying a
      reload for a pause shorter than one.
    * The request may still evict a unit that protection alone shields when it
      cannot wait that out (`world.req_budget`), but only if the eviction gets it
      served in time (its own load fits its budget) and costs no more than the
      request is willing to wait (a unit still in demand costs its reload).

    xc-tower-ubuntu 2026-12-02: flash_next evicted 2 s after a 57 s load, before
    serving (05:16:05); FLUX depth loads evicted 4, 7 and 9.5 min in by flash_next
    requests with under 60 s of budget left, each then waiting ~60 s for
    flash_next's own load (08:11:23, 08:43:30, 09:10:04)."""
    now = world.w.now
    pol = pol or PlannerPolicy()
    load_s = world.w.load_s or {}
    reload_s = float(load_s.get(p.kind, 0.0))
    age = now - p.loaded_at
    floor_until = p.loaded_at + u.min_residency_s
    until, held_by = floor_until, "floor"
    if p.last_busy_at > 0:
        # Kept idle at least as long as reloading it takes (ski rental: evicting
        # sooner risks paying the reload for a pause shorter than it).
        idle_until = p.last_busy_at + max(u.serve_grace_s, reload_s)
        if idle_until > until:
            until, held_by = idle_until, "idle"
    # What a waiting request is weighed against: an unserved load is about to serve
    # (its requester is waiting for it), and then has its grace; `unserved_protect_s`
    # only caps how long that expectation is believed.
    expected = until
    if not p.served and now < p.loaded_at + pol.unserved_protect_s:
        until, held_by = p.loaded_at + pol.unserved_protect_s, "unserved"
        expected = max(expected, now + u.serve_grace_s)
    queued = p.queued + sum(1 for r in world.w.requests if r.kind == p.kind)
    batch = queued > 0 and now < p.loaded_at + pol.batch_window_s
    if batch:
        until = max(until, p.loaded_at + pol.batch_window_s)
    arriving = p.loading and not p.served
    # Renewable protection (serve grace, reload time, a queue that keeps refilling)
    # ends one batch window after the request that wants the card began waiting: a
    # unit served every 20 s otherwise kept a two-card painting waiting forever
    # (flash_next critic calls vs FLUX depth, 2026-12-02 10:32). Its floor and an
    # arriving load are not renewable and still hold.
    #
    # ...and sooner when reloading it is cheaper than that: once the request has waited
    # as long as the unit takes to reload (or its serve grace, if longer), keeping it
    # costs the waiter more than evicting costs the stream (ski rental, from the waiter's
    # side). xc-tower-ubuntu 2026-12-04: drama3 was refused "flash_next served 1s ago and is
    # kept 60s" by a router stream that never paused; flash_next reloads in ~50 s.
    since = getattr(world, "req_since", None)
    if since is not None and not arriving:
        patience = min(pol.batch_window_s, max(reload_s, u.serve_grace_s)) if (
            reload_s or u.serve_grace_s) else pol.batch_window_s
        cap = max(since + patience, floor_until)
        if now >= cap:
            return None
        if cap < until:
            until = cap
            if cap == floor_until:
                held_by = "floor"
        batch = batch and now < cap
    if until - now <= 0:
        return None
    # Say what holds it: the caller's next move depends on it (wait for a load to
    # finish, for a batch to drain, or for a floor of a few seconds).
    if arriving:
        return (f"{p.kind} is still loading ({age:.0f}s since it was dispatched); a load "
                f"in progress is kept until it serves (at most {pol.unserved_protect_s:.0f}s)")
    if batch:
        return (f"{p.kind} has {queued} request(s) queued and serves that batch before the "
                f"card switches ({until - now:.0f}s left of batch_window_s)")
    why = {
        "floor": (f"residency floor: {p.kind} loaded {age:.0f}s ago is protected for "
                  f"{u.min_residency_s:.0f}s (min_residency_s)"),
        "idle": (f"{p.kind} served {now - p.last_busy_at:.0f}s ago and is kept "
                 f"{max(u.serve_grace_s, reload_s):.0f}s after its last use (serve grace, "
                 f"or its measured {reload_s:.0f}s reload)"),
        "unserved": (f"{p.kind} loaded {age:.0f}s ago and has not served yet; kept until it "
                     f"serves (at most {pol.unserved_protect_s:.0f}s)"),
    }[held_by]
    budget = getattr(world, "req_budget", None)
    # The wait is until it serves, but never past the end of its protection: at
    # 08:11:23 a load 26 s from its unserved cap was weighed as a 60 s wait
    # against a 59.7 s budget, and evicted.
    if not budget or min(expected, until) - now <= budget:
        return why
    # The request cannot wait it out. Evict only if that serves it in time, and
    # throws away no more than the request is worth waiting: a unit still in
    # demand costs its next caller its reload.
    own = float(load_s.get(requester_kind, 0.0))
    if own > budget:
        return (f"{why}; evicting it would not serve the request in time (its own load "
                f"takes {own:.0f}s, its budget is {budget:.0f}s)")
    in_demand = float((world.w.demand or {}).get(p.kind, 0.0)) >= 0.5
    if in_demand and reload_s > budget:
        return (f"{why}; {p.kind} is still in demand and its {reload_s:.0f}s reload costs "
                f"more than the request's {budget:.0f}s budget")
    return None


def _protected(world: "_World", p: Placement, u: Unit,
               pol: "Optional[PlannerPolicy]" = None, requester_kind: str = "") -> bool:
    """Is resident ``p`` shielded from eviction right now (see `_protection`)?"""
    return _protection(world, p, u, pol, requester_kind) is not None


def _evictable(world: _World, device_id: str, requester_prio: int, pol: PlannerPolicy,
               requester_kind: str = "") -> List[Placement]:
    """Residents of ``device_id`` a request at ``requester_prio`` may evict,
    best victims first: idle, least important, biggest help, cheapest to reload."""
    units = world.w.units
    cands: List[Placement] = []
    for p in world.resident[device_id].values():
        u = units[p.kind]
        if p.kind == requester_kind:
            continue                            # never evict yourself to make room for yourself
        if u.residency == Residency.HARD_PIN:
            continue
        if u.priority < requester_prio:         # more important: never a victim
            continue
        if u.priority == requester_prio and not _yields_at_equal_priority(
                world, p, u, requester_kind):
            continue                            # equal importance and still wanted
        if _protected(world, p, u, pol, requester_kind):          # anti-thrash
            continue
        if p.busy and not (pol.allow_busy_preemption or (world.yielding and (p.can_yield or world.yield_alone))):
            continue
        cands.append(p)
    cands.sort(key=lambda p: (p.busy, -units[p.kind].priority,
                              -_magnitude(units[p.kind].footprint),
                              units[p.kind].reload_cost))
    return cands


def _yields_for(world: _World, req: Request, kinds: List[str], pol: PlannerPolicy) -> List[Yield]:
    """The busy units that must step aside for a waiting ``req`` nothing else can place.

    Idle-only preemption needs an idle instant, and a unit served by a steady stream
    has none: each eviction attempt raced the next call and was refused
    (xc-tower-ubuntu 2026-12-24, a FLUX request waited 25 min for three attempts).
    The answer is to stop the stream, not to interrupt it. A unit is asked when

    * its callers have somewhere to go (`Placement.can_yield`), or the request has waited
      `yield_alone_after_s`. With one copy in the fleet the first never holds, and rank
      then meant nothing (zz-dragon 2027-01-01, zz-whitby down: a video waited its whole
      360 s behind qwen4_35b and was refused). The unit's callers are told to ask again;
    * the request outranks it by DECLARED priority. Waiting raises a request's claim on
      idle room; it never entitles it to stop more important work (dictation);
    * its protection against this request has run out (`_protection`: its floor, and at
      most one batch window or its own reload time of the request's waiting);
    * the request can still use the room: its own load fits the wait it has left.
    """
    if not req.wait_budget_s:
        return []
    world.yielding = True
    world.yield_alone = world.w.now - req.created_at >= pol.yield_alone_after_s
    try:
        for kind in kinds:
            u = world.w.units[kind]
            if float((world.w.load_s or {}).get(kind, 0.0)) > req.wait_budget_s:
                continue
            declared = req.priority if req.priority is not None else u.priority
            r = Request(**{**req.__dict__, "kind": kind})
            opt = (_best_placement(world, r, u, pol, declared)
                   or _best_span_placement(world, r, u, pol, declared))
            if opt is None:
                continue
            # An idle victim is held too, or it is busy again when the last one finishes.
            victims = {v.kind: v for v in opt.victims if v.can_yield or world.yield_alone}
            return [Yield(req.id, v.kind, v.device_id, f"{kind}, which is waiting for its room")
                    for v in victims.values()]
    finally:
        world.yielding = False
    return []


def _victims_to_free(world: _World, device_id: str, need: Res, requester_prio: int,
                     pol: PlannerPolicy, requester_kind: str = "",
                     unit: Optional[Unit] = None) -> Optional[List[Placement]]:
    """Minimal set of evictable resident units on ``device_id`` whose removal makes
    ``need`` fit. Evictable = lower priority than the requester (or equal priority
    while UNPINNED, idle and unwanted — see below), not HARD_PIN, past its
    min-residency, and (by default) idle. Returns None if even evicting all
    evictables would not fit."""
    units = world.w.units
    cands = _evictable(world, device_id, requester_prio, pol, requester_kind)
    chosen: List[Placement] = []
    freed = dict(world.free(device_id, unit))
    if _fits(need, freed):
        return []
    for p in cands:
        chosen.append(p)
        freed = _add(freed, world.charge(p))
        if _fits(need, freed):
            return chosen
    return None


def _victims_with_a_move(world: _World, device_id: str, need: Res, requester_prio: int,
                         pol: PlannerPolicy, requester_kind: str = "",
                         unit: Optional[Unit] = None) -> Optional[List[Placement]]:
    """``_victims_to_free`` when only a unit MORE important than the request is in the
    way, and that unit can step aside: idle, unprotected, and another card has free
    room for it. Priority shields a unit from being dropped, not from being moved: it
    keeps serving from the other card. (Dictation idle on the 24 GB card, the 8 GB
    card empty, and a 20 GB model refused, 2026-12-20.)

    One such unit at most, returned FIRST: `plan` relocates victims in this order, so
    the card it was promised is still free when its turn comes."""
    units = world.w.units
    others = _evictable(world, device_id, requester_prio, pol, requester_kind)
    movable = [p for p in world.resident[device_id].values()
               if p.kind != requester_kind and p not in others
               and units[p.kind].residency != Residency.HARD_PIN
               and not p.busy and p.leases <= 0
               and not p.span and units[p.kind].max_devices <= 1
               and not _protected(world, p, units[p.kind], pol, requester_kind)
               and _relocation_for(world, p, device_id, pol) is not None]
    for mover in sorted(movable, key=lambda p: units[p.kind].reload_cost):
        chosen, freed = [mover], _add(dict(world.free(device_id, unit)), world.charge(mover))
        for p in others:
            if _fits(need, freed):
                break
            chosen.append(p)
            freed = _add(freed, world.charge(p))
        if _fits(need, freed):
            return chosen
    return None


def _residency_floor_blocker(world: _World, device_id: str, need: Res,
                             requester_prio: int, pol: PlannerPolicy,
                             requester_kind: str = "",
                             unit: Optional[Unit] = None) -> Optional[str]:
    """Why (`_protection`) a load whose protection is what
    stands between ``need`` and this device — or None when the floor is not the
    blocker.

    Tells a Defer apart from an ordinary "no room": "no device can fit even
    with preemption" and "a 27B loaded 20 s ago is protected for 60 s" want
    opposite responses (wait vs widen), and the ledger record has to say which
    one a retrospective is looking at. The floor blocks when evicting every
    resident past its floor would still leave `need` unplaced, but evicting
    the young ones TOO would fit: the only thing between the request and the
    device is the anti-thrash protection, and protection is a wait, not a
    refusal of the request's worth.
    """
    units = world.w.units
    evictable: List[Placement] = []
    young: List[Placement] = []
    for p in world.resident[device_id].values():
        u = units[p.kind]
        if u.residency == Residency.HARD_PIN:
            continue
        if u.priority < requester_prio:         # more important: never a victim
            continue
        if u.priority == requester_prio and not _yields_at_equal_priority(
                world, p, u, requester_kind):
            continue
        if p.busy and not pol.allow_busy_preemption:
            continue
        (young if _protected(world, p, u, pol, requester_kind) else evictable).append(p)
    freed = dict(world.free(device_id, unit))
    if _fits(need, freed):
        return None                             # it fits as-is; no blocker
    for p in evictable:
        freed = _add(freed, world.charge(p))
    if _fits(need, freed):
        return None                             # the room exists without the young
    for p in young:
        freed = _add(freed, world.charge(p))
    if not _fits(need, freed):
        return None                             # even everything would not fit
    # Only protection stands between: say what holds the largest protected load.
    p = max(young, key=lambda p: _magnitude(units[p.kind].footprint))
    return _protection(world, p, units[p.kind], pol, requester_kind)


ARRIVAL_WINDOW_S = 300.0


def _pressure_active(world: _World, arrival: Placement) -> bool:
    """One split process leaves all its cards together. Require idle evidence on each."""
    for device in arrival.span or (arrival.device_id,):
        placement = world.resident.get(device, {}).get(arrival.kind)
        if placement is None or placement.busy or placement.leases > 0 or placement.loading:
            return True
    return False


def _recent_arrival(world: _World, device_id: str, now: float, pol: PlannerPolicy) -> Optional[Placement]:
    """The resident unit that arrived last on ``device_id``, if it arrived within
    ARRIVAL_WINDOW_S and other units were there before it: the load that pushed the card
    over budget. None when the card holds one unit or nothing arrived lately."""
    here = [p for p in world.resident[device_id].values()
            if world.w.units[p.kind].residency != Residency.HARD_PIN]
    if len(world.resident[device_id]) < 2 or not here:
        return None
    last = max(here, key=lambda p: p.loaded_at)
    others = [p for p in world.resident[device_id].values() if p.kind != last.kind]
    if now - last.loaded_at > ARRIVAL_WINDOW_S or not others or \
            all(o.loaded_at >= last.loaded_at for o in others):
        return None
    return last


def _shed_victim(world: _World, device_id: str, pol: PlannerPolicy,
                 wanted: "Optional[set]" = None) -> Optional[Placement]:
    """The single least-important evictable resident unit on a device, used to
    relieve *measured* over-budget pressure when there is no pending request to
    drive eviction. Evictable = not HARD_PIN, past its min-residency (anti-thrash),
    and idle unless busy-preemption is allowed. None if nothing may be shed.

    `wanted` is the set of kinds pending demand could be served by, and nothing
    in it is shed here. Evicting the unit the queue is waiting for relieves
    nothing — the space frees, the next rule loads it straight back, and on a
    27B that round trip is 2m15s of loading during which every caller gets a
    503. Demand-driven eviction still happens; it happens in rule 1, where the
    request that needs the room decides what moves."""
    units = world.w.units
    cands: List[Placement] = []
    for p in world.resident[device_id].values():
        u = units[p.kind]
        if u.residency == Residency.HARD_PIN:
            continue
        if wanted and p.kind in wanted:
            continue
        if _protected(world, p, u, pol):
            continue
        if p.busy and not pol.allow_busy_preemption:
            continue
        cands.append(p)
    if not cands:
        return None
    # idle first, least-important (highest priority int), biggest help, cheapest reload
    cands.sort(key=lambda p: (p.busy, -units[p.kind].priority,
                              -_magnitude(units[p.kind].footprint),
                              units[p.kind].reload_cost))
    return cands[0]


def _exclusive_victims(world: _World, device_id: str, unit: Unit,
                       pol: PlannerPolicy) -> "tuple[Optional[List[Placement]], str]":
    """(victims, blocker) for admitting an EXCLUSIVE unit to ``device_id``.

    A whole-device claim makes evictability — not size — the admission
    question: every other tenant of the device must be able to leave. An idle
    evictable tenant is evicted; a busy one defers the admission (idle-only
    preemption still applies); a HARD_PIN refuses it, named. Priority does NOT
    shield a tenant here — the claim is on the space, not on the work — but
    anti-thrash (`min_residency_s`) still protects a load that just arrived.
    """
    units = world.w.units
    victims: List[Placement] = []
    busy: List[Placement] = []
    pinned: List[Placement] = []
    young: List[Placement] = []
    for p in world.resident[device_id].values():
        if p.kind == unit.kind:
            continue                      # our own copy is reuse, not a tenant
        u = units[p.kind]
        if u.residency == Residency.HARD_PIN:
            pinned.append(p)
        elif p.busy and not pol.allow_busy_preemption:
            busy.append(p)
        elif _protected(world, p, u, pol, unit.kind):
            young.append(p)
        else:
            victims.append(p)
    if pinned:
        p = pinned[0]
        return None, (f"exclusive unit {unit.kind} needs device {device_id} empty; "
                      f"{p.kind} is HARD_PIN there")
    if busy:
        p = busy[0]
        return None, (f"exclusive unit {unit.kind} needs device {device_id} empty; "
                      f"{p.kind} is busy there (idle-only preemption); the admission waits")
    if young:
        p = max(young, key=lambda p: _magnitude(units[p.kind].footprint))
        return None, (f"{_protection(world, p, units[p.kind], pol, unit.kind)}; "
                      f"the room exists behind it")
    return victims, ""


def _exclusive_blocker(world: WorldState, unit: Unit,
                       pol: PlannerPolicy) -> "Optional[tuple[str, str]]":
    """(device_id, reason) of the first device a whole-device claim cannot take,
    for a refusal that names WHY — or None when nothing blocks it."""
    w = _World(world)
    for d in world.devices:
        if d.hosted or not _device_matches(d, unit.selector) or not _can_serve(unit, d):
            continue
        _victims, blocker = _exclusive_victims(w, d.id, unit, pol)
        if blocker:
            return d.id, blocker
    return None


def _host_pool_reason(world: "_World", unit: Unit) -> "Optional[str]":
    """Why the HOST pool refused this unit, or None when host RAM was not the
    binding dimension. Names the arithmetic — need, free, reserve — so an
    operator can check the figures against `free` without reading code (the
    host-memory-ledger §5 reason style). `host memory unmeasured` when no
    candidate host has a measurement at all: absence, not an empty pool.
    """
    need = _host_dims(_admission_need(unit))
    if not need:
        return None
    hosts = {world._host_of(d.id) for d in world.w.devices
             if _device_matches(d, unit.selector) and _can_serve(unit, d)}
    hosts.discard(None)
    if not any(h in world.w.hosts for h in hosts):
        return "host memory unmeasured"
    best = None
    for h in hosts:
        free = world.host_free(h or "")
        if not free or _fits(need, free):
            continue            # this host could hold the RAM; a card could not
        if best is None or _magnitude(free) > best[0]:
            reserve = world.w.host_reserve.get(h or "", {})
            best = (_magnitude(free),
                    f"insufficient host memory: need {dict(need)} > free "
                    f"{dict(free)} (host {h}, reserve {dict(reserve)})")
    return best[1] if best else None


def _card_blockers(world: "_World", device_id: str, unit: Unit, pol: PlannerPolicy,
                   eff_prio: int, kind: str) -> str:
    """What keeps ``unit`` off this card, in a few words: the lease on it, or each resident
    that will not leave and why, or the memory it is short of."""
    may_leave = {p.kind for p in _evictable(world, device_id, eff_prio, pol, kind)}
    stay = []
    for p in world.resident[device_id].values():
        u = world.w.units[p.kind]
        if p.kind == kind or p.kind in may_leave:
            continue
        stay.append(f"{p.kind} " + (
            "pinned" if u.residency == Residency.HARD_PIN
            else f"more important ({u.priority} against {eff_prio})" if u.priority < eff_prio
            else "busy" if p.busy else "loading" if p.loading else "kept for now"))
    lease = world.w.device_leases.get(device_id) or {}
    if lease.get("state") in {"draining", "exclusive", "expired_draining"}:
        return (f"leased by {lease.get('owner') or 'another job'} ({lease['state']})"
                + (f", and {', '.join(stay)}" if stay else ""))
    need = _device_dims(_admission_need(unit)).get("vram_bytes", 0.0)
    room = world.free(device_id, unit).get("vram_bytes", 0.0) + sum(
        world.charge(p).get("vram_bytes", 0.0) for p in world.resident[device_id].values() if p.kind in may_leave)
    size = f"{max(room, 0.0) / 2**30:.1f} of {need / 2**30:.1f} GiB"
    held = world.held(device_id).get("vram_bytes", 0.0)
    if held:
        size += f", {held / 2**30:.1f} held by small jobs or evictions"
    return f"{', '.join(stay) or 'too little memory'}; {size}"


def _refusal_by_card(world: "_World", req: Request, unit: Unit, pol: PlannerPolicy,
                     eff_prio: int, kind: str) -> str:
    """The refusal of a unit that needs host RAM the host has. It used to be the bare phrase:
    MiniMax H3 was refused 13 times on 2026-12-29 with nothing to say that the cards were
    leased or their model busy. Short and first, because callers cut the text (H3 at 240)."""
    cards = [d.id for d in world.w.devices
             if not d.hosted and _device_matches(d, {**unit.selector, **req.selector}) and _can_serve(unit, d)]
    said = "; ".join(f"{d}: {_card_blockers(world, d, unit, pol, eff_prio, kind)}" for d in cards)
    return "no device can fit even with preemption: " + (said or "no card here serves it")


def _device_fit_reason(world: "_World", unit: Unit, pol: PlannerPolicy,
                       eff_prio: int, kind: str) -> str:
    """The refusal, with the arithmetic: per candidate card, what the unit needs,
    what is free for it (reserve and measured foreign memory already taken), and
    the shortfall left after evicting everything evictable. Without the figures
    "no device can fit even with preemption" cost an afternoon on 2026-10-19: the
    27B was 1.9 GB short on a card whose 2.5 GB of other tenants' idle CUDA
    contexts are invisible to the planner as residents, and nothing said so.
    The leading phrase is kept: callers match on it."""
    need = _admission_need(unit, 1)
    source = "measured single-card layout" if (unit.footprint_by_cards or {}).get(1) else unit.footprint_source
    parts = []
    for d in world.w.devices:
        if d.hosted or not _device_matches(d, unit.selector) or not _can_serve(unit, d):
            continue
        free = world.free(d.id, unit)
        evictable = _evictable(world, d.id, eff_prio, pol, kind)
        residents = [p.kind for p in world.resident[d.id].values()]
        recoverable = {}
        for p in evictable:
            recoverable = _add(recoverable, world.charge(p))
        short = {k: need[k] - (free.get(k, 0.0) + recoverable.get(k, 0.0))
                 for k in need if need[k] > free.get(k, 0.0) + recoverable.get(k, 0.0) + _EPS}
        meas = (world.w.measured_free or {}).get(d.id, {})
        parts.append(
            f"{d.id}: {_card_blockers(world, d.id, unit, pol, eff_prio, kind)}; free {dict(free)} (measured free {dict(meas)}, reserve "
            f"{dict(world.reserve(d.id, unit))}), residents {residents or 'none'}, "
            f"evictable {[p.kind for p in evictable]}, "
            f"short by {short or 'nothing'} after eligible evictions")
    if not parts:
        return "no device can fit even with preemption"
    return (f"no device can fit even with preemption: {unit.kind} needs "
            f"{dict(need)} ({source}); " + "; ".join(parts))


@dataclass
class _Option:
    device_id: str
    cost: float
    victims: List[Placement]
    needs_load: bool
    # Resource left on this device AFTER the placement. Ties on cost are broken
    # by taking the TIGHTEST fit (best-fit bin packing): an 8 GB unit that can
    # sit beside an existing tenant should do so, and leave the empty card whole
    # for something that needs a whole card. First-fit leaves exactly the
    # fragmentation this avoids — two half-used cards and nowhere to put a 27B.
    slack: float = 0.0
    # A split placement (`_best_span_placement`): its devices, primary first,
    # the share charged on each and the budget handed over for each.
    devices: Tuple[str, ...] = ()
    shares: Dict[str, Res] = field(default_factory=dict)
    budgets: Dict[str, Res] = field(default_factory=dict)


def _contention_cost(world: _World, device_id: str, unit: Unit,
                     pol: PlannerPolicy) -> float:
    """Expected future thrash from putting ``unit`` on this device.

    For each same-class sibling already resident here that CANNOT co-reside with
    ``unit`` — the two together exceed what the device can hold — the pair will
    take turns evicting each other for as long as both are demanded. The
    expected price of that is the sibling's reload cost times how much demand is
    waiting for it, so:

        cost = w * SUM over contending siblings of  reload_cost(v) * demand(v)

    Three consequences, all of them the point:

    * A batch that alternates between two LLMs makes each one's demand high, so
      sharing a card costs a great deal and they settle one per card — without
      anything anywhere saying "one LLM per GPU".
    * A sibling nothing is asking for contributes nothing. Residency follows the
      workload, and stops paying to keep units apart when the alternation stops.
    * Siblings that genuinely FIT together are not contending at all and cost
      zero. Co-residence is only a problem when it cannot last.

    `demand` is queued + recently-seen work, so both halves of "historical
    precedence as well as what's upcoming" are in the same number.
    """
    if not unit.spread_group or pol.contention_weight <= 0:
        return 0.0
    need = _admission_need(unit)
    total = 0.0
    for p in world.resident.get(device_id, {}).values():
        if p.kind == unit.kind:
            continue                      # a warm copy of ourselves is reuse, not rivalry
        v = world.w.units.get(p.kind)
        if v is None or v.spread_group != unit.spread_group:
            continue
        # Do we actually contend? If both fit with the sibling still resident,
        # nobody evicts anybody and there is nothing to charge for.
        if _fits(need, world.free(device_id, unit)):
            continue
        total += v.reload_cost * float(world.w.demand.get(p.kind, 0.0))
    return pol.contention_weight * total


def _best_placement(world: _World, req: Request, unit: Unit, pol: PlannerPolicy,
                    eff_prio: int) -> Optional[_Option]:
    """Cheapest feasible device for ``req``: warm-resident (cost 0) beats load-in-free
    beats load-after-preemption. Encodes the place-vs-preempt (腾挪-here vs
    migrate-there) decision under one cost function."""
    best: Optional[_Option] = None
    for d in world.w.devices:
        if not _device_matches(d, {**unit.selector, **req.selector}):
            continue
        if world.w.device_leases.get(d.id, {}).get("state") in {
                "draining", "exclusive", "expired_draining"}:
            continue
        if not _can_serve(unit, d):
            continue
        if d.hosted:
            # No residency to arrange and no locality to speak of — the audio
            # leaves the host either way. Admission is purely "is it up, and is
            # there room in the concurrency budget", and the cost is the bias.
            if not d.available or not _hosted_has_room(world, d):
                continue
            opt = _Option(d.id, d.cost_bias, [], needs_load=False)
            if best is None or opt.cost < best.cost:
                best = opt
            continue
        if world.span_of(req.kind, d.id):
            continue    # one card of a split copy is not a copy; `_best_span_placement`
        loc_pen = 0.0 if (req.locality_host is None or req.locality_host == d.host_id) \
            else pol.locality_penalty
        # warm: a resident copy serves another lease for free
        if world.is_resident(req.kind, d.id):
            opt = _Option(d.id, 0.0 + loc_pen, [], needs_load=False,
                          slack=_magnitude(_sub(world.free(d.id, unit), _admission_need(unit, 1))))
        elif world.is_loading(req.kind, d.id):
            # A copy is already arriving here. Waiting for it needs no second
            # load and no second card, so it must cost LESS than loading again
            # elsewhere — otherwise the loading copy's own footprint makes its
            # card look full, the free card looks cheaper, and the request
            # duplicates the very unit it is waiting for. It costs MORE than
            # zero, so a copy that can serve now still wins (see the warm branch
            # above): half a reload is the expected wait, having arrived at a
            # uniformly random point during it.
            opt = _Option(d.id, unit.reload_cost / 2.0 + loc_pen, [], needs_load=False,
                          slack=_magnitude(_sub(world.free(d.id, unit), _admission_need(unit, 1))))
        elif unit.exclusive_device:
            # WHOLE-DEVICE CLAIM: every other tenant must be able to leave
            # (evictability is the admission question, not size), and the unit
            # is charged the device's entire capacity from here on.
            victims, blocker = _exclusive_victims(world, d.id, unit, pol)
            if blocker:
                continue
            # After every tenant leaves the device is EMPTY, and the reserve /
            # activation-headroom that `free()` holds back exist to protect
            # co-tenants who are all gone. A whole-device claim therefore fits
            # against the CAPACITY (and the host pool), not against
            # capacity - reserve - headroom — the latter could never admit a
            # 22 GiB claim on a 24 GB card (measured 2026-10-02: "the planner
            # could not place it on any device", exactly this arithmetic).
            # Less what the device MEASURED as held by nothing the planner places
            # (another process, a worker still loading after its in-flight record
            # lapsed): evicting tenants cannot return those bytes. Without this,
            # flash_next (22 GiB, exclusive) was started into 6.2 GiB free while
            # FLUX held the rest, and Strata died at cublasCreate
            # (xc-tower-ubuntu, 2026-12-02).
            freed = _sub(_sub(dict(d.capacity), world.foreign(d.id)), world.held(d.id))
            freed.update(world.host_free(d.host_id))
            for v in victims:
                freed = _add(freed, _host_dims(world.w.units[v.kind].footprint))
            if not _fits(_admission_need(unit, 1), freed):
                continue
            preempt_cost = sum(world.w.units[v.kind].reload_cost *
                               (1.0 + max(0.0, float(world.w.demand.get(v.kind, 0.0))))
                               for v in victims)
            busy_pen = sum(50.0 for v in victims if v.busy)   # discourage interrupting work
            opt = _Option(d.id, unit.reload_cost + loc_pen + preempt_cost + busy_pen
                          + _contention_cost(world, d.id, unit, pol),
                          victims, needs_load=True,
                          slack=_magnitude(_sub(freed, _admission_need(unit, 1))))
        elif _fits(_admission_need(unit, 1), world.free(d.id, unit)):
            opt = _Option(d.id, unit.reload_cost + loc_pen
                          + _contention_cost(world, d.id, unit, pol), [], needs_load=True,
                          slack=_magnitude(_sub(world.free(d.id, unit), _admission_need(unit, 1))))
        else:
            victims = _victims_to_free(world, d.id, _admission_need(unit, 1), eff_prio, pol,
                                       req.kind, unit=unit)
            if victims is None:
                victims = _victims_with_a_move(world, d.id, _admission_need(unit, 1), eff_prio,
                                               pol, req.kind, unit=unit)
            if victims is None:
                continue
            preempt_cost = sum(world.w.units[v.kind].reload_cost *
                               (1.0 + max(0.0, float(world.w.demand.get(v.kind, 0.0))))
                               for v in victims)
            busy_pen = sum(50.0 for v in victims if v.busy)   # discourage interrupting work
            freed = world.free(d.id, unit)
            for v in victims:
                freed = _add(freed, world.charge(v))
            opt = _Option(d.id, unit.reload_cost + loc_pen + preempt_cost + busy_pen
                          + _contention_cost(world, d.id, unit, pol),
                          victims, needs_load=True,
                          slack=_magnitude(_sub(freed, _admission_need(unit, 1))))
        if best is None or (opt.cost, opt.slack) < (best.cost, best.slack):
            best = opt
    return best


def _split_shares(need: Res, avail: Mapping[str, Res], minimum: Res) -> Optional[Dict[str, Res]]:
    """Each device's share of ``need``, or None when the devices cannot hold it.

    Every device gets at least ``minimum`` (a card holding less is not worth
    using) and the rest goes to the device with the most room first, so the
    slack collects on as few cards as possible."""
    order = sorted(avail, key=lambda d: -_magnitude(_device_dims(avail[d])))
    shares: Dict[str, Dict[str, float]] = {d: {} for d in order}
    for k, total in _device_dims(need).items():
        floor = float(minimum.get(k, 0.0))
        if any(avail[d].get(k, 0.0) + _EPS < floor for d in order):
            return None
        left = total - floor * len(order)
        for d in order:
            extra = max(0.0, min(avail[d].get(k, 0.0) - floor, left))
            shares[d][k] = floor + extra
            left -= extra
        if left > _EPS:
            return None
    return shares


def _best_span_placement(world: _World, req: Request, unit: Unit, pol: PlannerPolicy,
                         eff_prio: int) -> Optional[_Option]:
    """Cheapest set of 2..`max_devices` devices of ONE host that together hold
    ``unit``. Same cost function as `_best_placement`: a split copy already
    resident costs 0, one arriving half a reload, a new one a reload plus every
    eviction it needs, plus `span_penalty` per extra card."""
    if unit.max_devices < 2 or unit.exclusive_device:
        return None
    eligible: Dict[str, List[str]] = {}
    for d in world.w.devices:
        if (d.hosted or not _device_matches(d, {**unit.selector, **req.selector})
                or not _can_serve(unit, d)
                or world.w.device_leases.get(d.id, {}).get("state") in {
                    "draining", "exclusive", "expired_draining"}):
            continue
        eligible.setdefault(d.host_id, []).append(d.id)
    best: Optional[_Option] = None
    for host_id, ids in eligible.items():
        loc_pen = 0.0 if (req.locality_host is None or req.locality_host == host_id) \
            else pol.locality_penalty
        # A split copy that exists is reused on exactly its devices.
        for did in ids:
            span = world.span_of(req.kind, did)
            if span and span[0] == did and all(x in ids for x in span):
                p = world.resident[did][req.kind]
                cost = (unit.reload_cost / 2.0 if p.loading else 0.0) + loc_pen
                opt = _Option(did, cost, [], needs_load=False, devices=span,
                              shares={x: dict(world.resident[x][req.kind].share) for x in span},
                              budgets={x: _add(world.free(x, unit), world.resident[x][req.kind].share)
                                       for x in span})
                if best is None or opt.cost < best.cost:
                    best = opt
        for k in range(2, min(unit.max_devices, len(ids)) + 1):
            need = _admission_need(unit, k)     # what this many cards need in all
            for combo in itertools.combinations(sorted(ids), k):
                if any(world.span_of(req.kind, x) for x in combo):
                    continue
                avail = {x: dict(world.free(x, unit)) for x in combo}
                victims: List[Placement] = []
                shares = _split_shares(need, avail, unit.per_device_min)
                if shares is None:
                    # Evict the best victims across the set, one at a time,
                    # until the set holds the unit. A split victim gives back
                    # its share on every card of this set it occupies.
                    pool = sorted(
                        {(p.kind, x): p for x in combo
                         for p in _evictable(world, x, eff_prio, pol, req.kind)}.values(),
                        key=lambda p: (p.busy, -world.w.units[p.kind].priority,
                                       -_magnitude(world.w.units[p.kind].footprint),
                                       world.w.units[p.kind].reload_cost))
                    gone = set()
                    for v in pool:
                        if v.kind in gone and v.span:
                            continue
                        victims.append(v)
                        rows = ([world.resident[x][v.kind] for x in v.span if x in combo]
                                if v.span else [v])
                        for r in rows:
                            # Never more than the card holds less its reserve: an
                            # exclusive victim is charged the WHOLE card, and adding
                            # that back gave a split a 25.77 GB share of a 25.77 GB
                            # card, over budget by the reserve the moment it was
                            # resident, and shed (xc-tower-ubuntu 2026-12-02 10:30).
                            room = _sub(world.devices[r.device_id].capacity,
                                        world.reserve(r.device_id, unit))
                            back = _add(avail[r.device_id], world.charge(r))
                            avail[r.device_id] = {k: (min(v, room[k]) if k in room else v)
                                                  for k, v in back.items()}
                        gone.add(v.kind)
                        shares = _split_shares(need, avail, unit.per_device_min)
                        if shares is not None:
                            break
                if shares is None:
                    continue
                host_need = _host_dims(need)
                if host_need:
                    host_avail = dict(world.host_free(host_id))
                    for v in victims:   # one entry per evicted copy
                        host_avail = _add(host_avail, _host_dims(world.w.units[v.kind].footprint))
                    if not _fits(host_need, host_avail):
                        continue
                primary = max(combo, key=lambda x: _magnitude(_device_dims(shares[x])))
                devices = (primary,) + tuple(x for x in combo if x != primary)
                preempt_cost = sum(world.w.units[v.kind].reload_cost *
                                   (1.0 + max(0.0, float(world.w.demand.get(v.kind, 0.0))))
                                   for v in victims)
                busy_pen = sum(50.0 for v in victims if v.busy)
                cost = (unit.reload_cost + loc_pen + preempt_cost + busy_pen
                        + pol.span_penalty * (k - 1)
                        + sum(_contention_cost(world, x, unit, pol) for x in combo))
                slack = sum(_magnitude(_sub(_device_dims(avail[x]), shares[x])) for x in combo)
                opt = _Option(primary, cost, victims, needs_load=True, slack=slack,
                              devices=devices, shares=shares,
                              budgets={x: dict(avail[x]) for x in combo})
                if best is None or (opt.cost, opt.slack) < (best.cost, best.slack):
                    best = opt
    return best


def _relocation_for(world: _World, victim: Placement, from_device: str,
                    pol: PlannerPolicy) -> Optional[str]:
    """Somewhere else this preempted unit fits right now, or None.

    Eviction under pressure treats a resident unit as expendable: it is dropped
    and only comes back through the SOFT_PIN restore, a debounce later. But when
    a big unit needs a whole card and a small one happens to be sitting on it,
    the right move is not to drop the small one — it is to MOVE it to the card
    that still has room. Same reload cost either way; the difference is whether
    it keeps serving.

    Only devices that fit it with no preemption of their own are candidates: a
    relocation that itself needs to evict somebody is a chain this planner does
    not attempt in one cycle.
    """
    unit = world.w.units.get(victim.kind)
    if unit is None:
        return None
    need = _admission_need(unit)
    best_id, best_slack = None, None
    for d in world.w.devices:
        if d.id == from_device or d.hosted:
            continue
        if not _device_matches(d, unit.selector) or not _can_serve(unit, d):
            continue
        if world.w.device_leases.get(d.id, {}).get("state") in {
                "draining", "exclusive", "expired_draining"}:
            continue
        if not _fits(need, world.free(d.id, unit)):
            continue
        slack = _magnitude(_sub(world.free(d.id, unit), need))
        if best_slack is None or slack < best_slack:
            best_id, best_slack = d.id, slack
    return best_id


def plan(world: WorldState, policy: Optional[PlannerPolicy] = None) -> Plan:
    """Compute the residency/placement plan for ``world``. Pure function."""
    pol = policy or PlannerPolicy()
    W = _World(world)

    # 0) Relieve MEASURED over-budget pressure. If a device's reconciled free is
    #    negative — real free fell below what the static footprints assumed (an
    #    external process grabbed VRAM, a model is bigger than declared, etc.) —
    #    shed idle, non-pinned, least-important units until non-negative. Honours
    #    anti-thrash + idle-only; a no-op when free >= 0 (the steady state).
    # WHAT THE QUEUE IS WAITING FOR IS NOT SPARE CAPACITY.
    #
    # Shedding the unit pending demand wants relieves nothing: the space frees,
    # rule 1 loads it straight back, and nobody is served in between. On a 27B
    # that round trip is 2m15s. Measured on node-a 2026-09-18, with
    # three applications all asking for the same abliterated 27B: loaded
    # 21:54:21, evicted 21:54:23; loaded 21:56:50, evicted 21:56:51; loaded
    # 22:18:46, evicted 22:18:50 — "relieve measured over-budget pressure"
    # every time, on a card whose only tenant WAS the thing being asked for.
    # The model spent its life loading and every caller got a 503.
    #
    # Demand-driven eviction is unaffected: rule 1 evicts what it must to place
    # a request, and it will not evict a unit to make room for itself.
    wanted_kinds: set = set()
    for _r in world.requests:
        wanted_kinds.update(candidate_kinds(world, _r))

    for d in world.devices:
        if d.hosted:
            continue    # no bytes to reclaim, and its units are not evictable
        guard = 0
        # THE LOAD THAT WAS WRONG PAYS. Pressure right after a load means that load holds
        # more than it declared: it is shed (`footprint_exceeded`), and no established
        # resident is evicted to make up for it. zz-leaky 2026-12-03: a qwen TTS load
        # declared 8.7 GB, held 8.97 GiB, and the relief evicted inkling_mini, which was
        # serving five histo stories. The node records the real figure it measured, so the
        # next grant plans for it.
        arrival = _recent_arrival(W, d.id, world.now, pol)
        while any(v < -_EPS for v in W.free(d.id).values()) and guard < 64:
            guard += 1
            if arrival is not None and arrival.kind in W.resident[d.id]:
                # Eviction precedes all loads on this host. A busy peer
                # refuses it, blocking even requests for an unrelated card.
                # Leave this card charged until its arrival is idle. Never
                # transfer an active arrival's deficit to an older neighbour.
                if _pressure_active(W, arrival):
                    break
                if world.now - arrival.loaded_at < world.units[arrival.kind].min_residency_s:
                    break    # anti-thrash: inside its floor nothing is shed, the others least of all
                deficit = -min(W.free(d.id).values())
                W.evict(arrival.kind, d.id,
                        f"footprint_exceeded: {arrival.kind} loaded "
                        f"{world.now - arrival.loaded_at:.0f}s ago holds about "
                        f"{deficit / 1e9:.2f} GB more than it declared; it is shed, not the "
                        f"units already here", caused_by="footprint_exceeded")
                arrival = None
                continue
            victim = _shed_victim(W, d.id, pol, wanted_kinds)
            if victim is None:
                break
            # AND, with nothing pending at all, do not empty the device.
            #
            # `wanted_kinds` is empty between requests, and a warm-on-start
            # load lands exactly there: unit resident, queue empty, reconciled
            # free negative because that unit is large. Shedding the only
            # tenant then relieves nothing — no one is waiting for the space,
            # and the soft-pin reloads it. Measured on node-a after
            # the `wanted_kinds` guard was already deployed: loaded 22:43:00,
            # evicted 22:43:05, for the fourth time that hour.
            #
            # A request on another device is not a reason to empty this one.
            # A request eligible here may still reclaim space, and rule 1
            # retains normal priority and minimum-residency admission.
            if len(W.resident[d.id]) <= 1 and not any(
                    _can_serve(world.units[k], d)
                    and _device_matches(d, {**world.units[k].selector, **r.selector})
                    for r in world.requests for k in candidate_kinds(world, r)
                ):
                break
            W.evict(victim.kind, d.id, "relieve measured over-budget pressure",
                    caused_by="pressure")

    # 1) Honour pending demand, most-important (after aging) first, then FIFO.
    # `.get`, not `[]`. The loop below handles an unknown kind by deferring it
    # with a reason — but the SORT KEY ran first and raised KeyError, so the
    # whole plan died instead of one request being deferred. A broker turned
    # that exception into `granted: True` and a node loaded a model onto a card
    # the planner had never cleared. An unknown kind sorts last (there is
    # nothing to be urgent about) and is deferred where it always should have
    # been.
    _UNKNOWN = Unit(kind="", footprint={}, priority=1_000_000)

    def _unit_for(r: Request) -> Optional[Unit]:
        """First kind this request could be served by, for ordering purposes."""
        for k in candidate_kinds(world, r):
            u = world.units.get(k)
            if u is not None:
                return u
        return None

    reqs = sorted(
        world.requests,
        key=lambda r: (_eff_priority(r, _unit_for(r) or _UNKNOWN, world.now, pol),
                       r.created_at, r.id),
    )
    for req in reqs:
        W.req_budget = req.wait_budget_s
        W.req_since = req.created_at
        # A request may NAME a unit or merely STATE WHAT IT NEEDS. The caller
        # should not have to know which model is loaded, on which card, or
        # whether anything has to move to make room — that is the whole point of
        # routing inference through a residency planner. Candidates come back
        # cheapest-outcome-first, so a requirement is served by something already
        # resident when one qualifies, and only otherwise causes a load.
        cands = [k for k in candidate_kinds(world, req) if k in world.units]
        if not cands:
            # Keep the reason specific: a named kind nobody registered and a
            # requirement nothing satisfies are different operator problems.
            W.defer(req, f"no unit satisfies {dict(req.requires)}" if req.requires
                    else "unknown kind")
            continue
        unit = None
        opt = None
        for kind in cands:
            u = world.units[kind]
            e = _eff_priority(req, u, world.now, pol)
            r = Request(**{**req.__dict__, "kind": kind})
            o = _best_placement(W, r, u, pol, e)
            s = _best_span_placement(W, r, u, pol, e)
            if s is not None and (o is None or (s.cost, s.slack) < (o.cost, o.slack)):
                o = s
            if o is not None:
                unit, opt, eff = u, o, e
                break
        if opt is None or unit is None:
            reason = "no device can fit even with preemption"
            if u is not None and not u.exclusive_device and not _host_dims(_admission_need(u)):
                reason = _device_fit_reason(W, u, pol, e, kind)
            if u is not None and u.exclusive_device:
                # A whole-device claim fails on EVICTABILITY, and the refusal
                # names the tenant that will not leave (spec: "A unit may claim
                # a whole device") — or on the HOST pool, which the claim does
                # not buy (its `ram_bytes` still fit one machine's RAM).
                blk = _exclusive_blocker(world, u, pol)
                if blk is not None:
                    reason = blk[1]
                elif _host_dims(_admission_need(u)):
                    reason = _host_pool_reason(W, u) or reason
            elif u is not None and _host_dims(_admission_need(u)):
                # Which card and why first, for callers that cut the text; the arithmetic after it.
                reason = _host_pool_reason(W, u) or (_refusal_by_card(W, req, u, pol, e, kind) + " | "
                                                     + _device_fit_reason(W, u, pol, e, kind))
            # Say WHY when the why is a residency floor: a young load that
            # would otherwise be the victim is protected, and the caller
            # should wait for the floor, not give up on the request.
            blocker = (None if (u is not None and u.exclusive_device) else
                       next(
                           (b for d in world.devices if not d.hosted
                            for b in [_residency_floor_blocker(
                                W, d.id, _admission_need(u), e, pol, kind, unit=u)] if b),
                           None))
            if blocker is not None:
                reason = f"{blocker}; the room exists behind it"
            yields = _yields_for(W, req, cands, pol)
            if yields:
                reason = (f"{', '.join(y.kind for y in yields)} asked to finish and step aside; "
                          "the room exists behind it")
                W.actions.extend(yields)
            W.defer(req, reason)
            continue
        req = Request(**{**req.__dict__, "kind": unit.kind})
        moved = {}
        for v in opt.victims:
            if not W.is_present(v.kind, v.device_id):
                continue    # a split victim already left with its other card
            W.evict(v.kind, v.device_id,
                    f"preempted by {req.kind} (prio {eff})",
                    caused_by=req.owner)
            # Move it rather than drop it, when somewhere else has room. This is
            # the case the operator hits constantly: a small model took the empty
            # card, a model that needs a whole card arrives, and the small one
            # should step aside — not disappear until a debounce brings it back.
            dest = None if (v.span or W.w.units[v.kind].max_devices > 1) else \
                _relocation_for(W, v, v.device_id, pol)
            if dest is not None and dest in opt.devices:
                dest = None     # the split is about to take that card too
            if dest is not None:
                W.load(v.kind, dest, f"relocated from {v.device_id} to make room for {req.kind}",
                       caused_by=req.owner)
                moved[v.kind] = dest
        if opt.needs_load and opt.devices:
            W.load_span(req.kind, opt.devices, opt.shares, opt.budgets,
                        f"demand: {req.id}", caused_by=req.owner)
        elif opt.needs_load:
            W.load(req.kind, opt.device_id, f"demand: {req.id}",
                   caused_by=req.owner)
        if opt.victims:
            dropped = sorted(v.kind for v in opt.victims if v.kind not in moved)
            parts = []
            if moved:
                parts.append("after relocating "
                             + ", ".join(f"{k}->{d}" for k, d in sorted(moved.items())))
            if dropped:
                parts.append("after evicting " + ", ".join(dropped))
            why = "; ".join(parts)
        elif opt.needs_load:
            why = "loaded on demand"
        else:
            why = "resident"
        # The budget is the device's free resources as of NOW in the working
        # copy — after the evictions above and the load below were committed —
        # which is exactly what this unit may occupy.
        if opt.devices:
            W.grant(req, opt.device_id, why, budget=opt.budgets[opt.device_id],
                    devices=opt.devices, budgets=opt.budgets, shares=opt.shares)
        else:
            W.grant(req, opt.device_id, why, budget=W.free(opt.device_id))
    W.req_budget = None                         # later rules place no request
    W.req_since = None

    # 2) HARD_PIN floor: guarantee >= min_resident warm replicas (mandatory).
    for kind, unit in world.units.items():
        if unit.residency != Residency.HARD_PIN:
            continue
        floor = max(1, unit.min_resident) if unit.min_resident else 1
        while W.replicas(kind) < floor:
            placed = _place_warm(W, kind, unit, pol, mandatory=True)
            if not placed:
                break

    # 3) SOFT_PIN restore (best-effort, debounced): bring preferred-warm units back
    #    once pressure has settled and there is room WITHOUT preempting anyone.
    for kind, unit in world.units.items():
        # `is_present`, not `is_resident`: a copy already on its way is a copy.
        # Asking "can it serve yet?" here is what started a second one beside it.
        if unit.residency != Residency.SOFT_PIN or W.is_present(kind):
            continue
        evicted_at = world.last_evicted_at.get(kind)
        if evicted_at is not None and (world.now - evicted_at) < unit.restore_debounce_s:
            continue   # still cooling down — don't thrash
        _place_warm(W, kind, unit, pol, mandatory=False)

    return Plan(tuple(W.actions))


def _place_warm(world: _World, kind: str, unit: Unit, pol: PlannerPolicy,
                mandatory: bool) -> bool:
    """Make ``kind`` resident on the best device with free room. For ``mandatory``
    (HARD_PIN floor) preemption of lower-priority idle units is allowed; for
    best-effort (SOFT_PIN restore) only free space is used."""
    best_dev = None
    best_free = -1.0
    victims_for: Dict[str, List[Placement]] = {}
    for d in world.w.devices:
        if d.hosted:
            continue    # nothing to keep warm there; a pin floor it cannot hold
        if not _device_matches(d, unit.selector):
            continue
        if not _can_serve(unit, d):
            continue
        if _fits(_admission_need(unit), world.free(d.id, unit)):
            slack = _magnitude(world.free(d.id, unit))
            if slack > best_free:
                best_free, best_dev = slack, d.id
        elif mandatory:
            victims = _victims_to_free(world, d.id, _admission_need(unit), unit.priority, pol,
                                       unit=unit)
            if victims is not None:
                victims_for[d.id] = victims
    if best_dev is not None:
        world.load(kind, best_dev, "soft-pin restore" if not mandatory else "hard-pin floor",
                   caused_by="soft-pin restore" if not mandatory else "hard-pin floor")
        return True
    if mandatory and victims_for:
        dev = min(victims_for, key=lambda k: sum(world.w.units[v.kind].reload_cost
                                                 for v in victims_for[k]))
        for v in victims_for[dev]:
            world.evict(v.kind, dev, f"preempted for hard-pin {kind}",
                        caused_by="hard-pin floor")
        world.load(kind, dev, "hard-pin floor", caused_by="hard-pin floor")
        return True
    return False
