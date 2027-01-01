"""fleet_rank.py — where should this request START, given the whole fleet.

A **pure function** over a fleet view: no I/O, no ambient clock, time passed in.
Same discipline as `planner.py`, `membership.py` and `fleet_scheduler.py`, and
for the same reason — the interesting behaviour is the ordering, and ordering
that needs a socket to test is ordering nobody tests.

What it is NOT, which is most of the design:

* **Not a replacement for the client picker.** Local probing, quarantine and
  failover are what keep dictation alive through a dead route. This only keeps a
  client from *starting* on the wrong continent; the picker re-measures the fine
  detail itself, which is why distances are bucketed into BANDS rather than
  compared as raw milliseconds. Bands also keep the order stable under jitter,
  which raw millis are not.
* **Not a source of region.** Region is operator policy and lives on the grant.
  The caller applies its own region filter — the hub knows which regions an
  account is allowed; the fleet broker must never decide policy.
* **Not authoritative.** The response carries `generated_at` and `ttl_s`;
  consumers discard past the TTL. A stale ranking is worse than none, and costs
  at most one bad first guess, because the picker still probes and fails over.

The order is lexicographic and each level is there for a reason:

1. **distance band from the vantage.** The first-order fact. A distant idle GPU
   does not repay the round trip to reach it.
2. **load, ascending, within a band.** Queue depth is primary and pressure may
   only RAISE it — device pressure is dominated by the resident model's weights,
   not by queued work, so two idle engines holding the same model report
   byte-identical pressure and cannot break a tie between themselves. Six
   concurrent ASR requests moved pressure by under half a percent. This is the
   same rule the client picker uses; they must not diverge.
   A candidate with NO OPINION on load sorts after every candidate that has one —
   silence is not idleness — but still ahead of anything in a worse band.
   Within a band, a BUSY candidate (`in_flight >= BUSY_IN_FLIGHT`) sorts after
   a free one before any preference is consulted.
3. **`prefer` clauses, within a band.** A soft objective (native streaming,
   measured latency) breaks ties between candidates that are roughly equally
   close — the same band — and never outranks distance or a queue. They sit
   between the busy tier and the exact load value of level 2. Owner rule
   2026-11-04: China phones route by measured distance.
4. **`target_id`**, so the order is total and deterministic.
"""
from __future__ import annotations

import statistics
import time
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .planner import _SPECIALIST_ONLY_ATTRS as _SPECIALIST_ATTRS, _specialist_only
from .preferences import observation, preference_key
from .requirements import MEASURED, attrs_meet, clause_meets, split_key

from .ledger import distance_band

DEFAULT_TTL_S = 60.0

# Sort order of the bands. `unknown` last: a distance we failed to measure is not
# evidence of nearness, and treating it as such is how a fleet sends work across
# an ocean on the strength of having no reading.
_BAND_ORDER = {"<50": 0, "<200": 1, "<600": 2, ">=600": 3, "unknown": 4}
# Kinds whose model loads in seconds, so a near load beats a warm copy an ocean away
# (see "SPEECH DOES NOT CROSS AN OCEAN" in `rank`).
_SPEECH_KINDS = {"asr", "polyasr", "polyasr_first_speaker", "asr_first_speaker"}
# Text-to-speech engines serve one request at a time, so their `in_flight` IS a queue.
_TTS_KINDS = {"polytts", "qwen", "voxcpm", "cosyvoice", "dots"}
TTS_DEEP_QUEUE = 4
_NEAR_BANDS, _FAR_BANDS = {"<50", "<200"}, {"<600", ">=600"}


@dataclass(frozen=True)
class RankedTarget:
    """One candidate, with the inputs used to place it.

    Carries `outcome`/`reason` for every row — including the ones filtered out —
    because this same list is what the decision ledger records, and a filtered
    candidate has to be a ROW with a reason rather than an omission. The absent
    row is exactly what stops a later reader from saying "it should have gone
    to X".
    """
    target_id: str
    node: str
    host_id: Optional[str]
    device_id: Optional[str]
    # Where the node says it is. Carried, never ranked on: ordering is measured
    # distance, and region is operator policy the CALLER applies (see the
    # module header and `hostd.fleet_rank`). Carrying it is what lets the
    # caller apply that policy without a hardcoded host list of its own.
    region: Optional[str]
    state: str
    ready: bool
    distance_ms: Optional[float]
    distance_band: str
    load: Optional[Dict[str, Any]]
    inputs_at: Optional[float]
    outcome: str                       # chosen | ranked | filtered
    reason: str
    rank: Optional[int] = None
    # What the node says it HAS, beyond the kind it serves: a TTS server's
    # voice ids, an ASR's models. Distinct from `labels`, which are device
    # selectors matched one-to-one for a lease; this is an inventory, and its
    # values are usually lists. Carried for the same reason as `region` and
    # ranked on for the same reason as `region` — never. It is what lets a
    # caller state "a polytts that has THIS voice" in the request instead of
    # keeping a table of which host holds what, a table that is wrong the
    # first time somebody clones a voice.
    inventory: Optional[Dict[str, Any]] = None
    preferences: Optional[List[Dict[str, Any]]] = None
    # Expected seconds to a finished answer (`finish_estimate`), when the
    # finish-time rule priced this target; None otherwise.
    finish_s: Optional[float] = None

    def to_wire(self) -> dict:
        result = {"target_id": self.target_id, "node": self.node,
                  "host_id": self.host_id, "device_id": self.device_id,
                  "region": self.region, "inventory": self.inventory,
                  "distance_ms": self.distance_ms,
                  "distance_band": self.distance_band,
                  "load": self.load, "rank": self.rank, "reason": self.reason}
        result["preferences"] = self.preferences
        result["finish_s"] = self.finish_s
        return result


def load_value(load: Optional[Dict[str, Any]]) -> Optional[float]:
    """Fold a node's load report into one 0..1 number, or None for no opinion.

    Queue depth normalized (soft-saturating at 8, roughly where a single consumer
    GPU stops being interactive) and pressure taking the MAX of the two — so
    pressure can raise the estimate but never mask a queue. Identical to the
    client picker's rule; a fleet that ordered by one measure while the client
    ordered by another would spend its time undoing itself.
    """
    if not isinstance(load, dict):
        return None
    p = load.get("pressure")
    p = float(p) if isinstance(p, (int, float)) and 0.0 <= float(p) <= 1.0 else None
    n = load.get("in_flight")
    q = min(1.0, float(n) / 8.0) if isinstance(n, (int, float)) and n >= 0 else None
    if p is None:
        return q
    if q is None:
        return p
    return max(p, q)


# Queued requests at which a candidate counts as BUSY: one stream in flight is
# ordinary sharing, two more is a queue the next dictation waits behind. Counted
# from `in_flight` only — resting pressure measures how much model is loaded,
# not capacity to serve, and is not comparable across device classes.
BUSY_IN_FLIGHT = 2


def _load_tier(load: Optional[Dict[str, Any]]) -> int:
    """0 free, 1 busy (`in_flight >= BUSY_IN_FLIGHT`), 2 no opinion.

    Load in coarse form so it can rank ahead of a preference without letting a
    0.01 pressure difference decide everything; the exact value still breaks
    ties after the preferences. Silence sorts last — it is not idleness.
    """
    if load_value(load) is None:
        return 2
    n = load.get("in_flight")
    return 1 if isinstance(n, (int, float)) and n >= BUSY_IN_FLIGHT else 0


def _region_median_distance(view: dict, region_name: str, node_host: Optional[str],
                            local_if_member: bool = False) -> Optional[float]:
    """Median measured link ms from hosts in `region_name` to `node_host`, or None.

    `links` rows measure OTHER hosts, never self, so a node on a single-host
    region has no measured self-link. Only when `local_if_member` (a `region:<r>`
    vantage asking about a target physically IN region `r`, which is local to
    the region by construction) may a member with no measured pair read as local
    0 ms. A `host:<id>` vantage never gets a fabricated 0 ms for another host:
    unmeasured there stays None (explicit uncertainty)."""
    name = region_name.lower()
    links: List[float] = []
    for host_id, host in (view.get("hosts") or {}).items():
        host = host or {}
        if _host_region(host) != name:
            continue
        ms = (host.get("links") or {}).get(node_host)
        if isinstance(ms, (int, float)):
            links.append(float(ms))
    if not links:
        own = (view.get("hosts") or {}).get(node_host) or {}
        if local_if_member and node_host and _host_region(own) == name:
            return 0.0
        return None
    return statistics.median(links)


def distance_to(view: dict, node_host: Optional[str], node_row: dict,
                vantage: str) -> Optional[float]:
    """Measured distance from `vantage` to this node, or None for no opinion.

    * `direct` — the fleet broker's own `probe_ms`. Honest but single-vantage.
    * `host:<id>` — that host's own measured link row; when that pair has no
      row, the median of that host's region links (never another region's).
      `0.0` for `host:<id>` is returned ONLY for the asking host itself; a `region:<r>`
      vantage treats a target physically in region `r` as region-local.
      Zero to itself: a node on the asking host is local.
    * `relay:<id>` — the relay's own measured distance to the node's host, when
      the relay reports one.
    * `region:<r>` — the MEDIAN of the measured link rows of the hosts in
      region `r` to the node's host. A caller off the tailnet has no links row
      of its own; rather than answer from the fleet broker's vantage (which is
      wherever the broker happens to sit), it borrows the region's own
      measurements — the same links a node inside that region would use.
      Unmeasured pairs contribute nothing; no row at all means no opinion.

    None means UNMEASURED, which sorts last. It never becomes a default: a
    default distance is a guess wearing a measurement's clothes. None of these
    vantages is a region eligibility filter: `allow_regions` is separate.
    """
    if vantage in ("direct", "", None):
        ms = node_row.get("probe_ms")
        return float(ms) if isinstance(ms, (int, float)) else None
    if ":" not in vantage:
        return None
    scope, name = vantage.split(":", 1)
    if scope == "host":
        if node_host and node_host == name:
            return 0.0
        row = (view.get("hosts", {}).get(name, {}) or {}).get("links") or {}
        ms = row.get(node_host)
        if isinstance(ms, (int, float)):
            return float(ms)
        own_host = (view.get("hosts") or {}).get(name) or {}
        own_region = _host_region(own_host)
        return _region_median_distance(view, own_region, node_host) if own_region else None
    if scope == "relay":
        row = (view.get("relays", {}) or {}).get(name) or {}
        ms = (row.get("links") or {}).get(node_host)
        return float(ms) if isinstance(ms, (int, float)) else None
    if scope == "region":
        return _region_median_distance(view, name, node_host, local_if_member=True)
    return None

def _is_first_speaker_unit(unit: dict) -> bool:
    return (unit.get("kind") == "asr_first_speaker"
            or (unit.get("attributes") or {}).get("first_speaker") is True)


def _serving_units(node: dict, kind: str) -> List[dict]:
    """A unit name or class is more specific than the node's service name."""
    units = [u for u in node.get("units") or [] if isinstance(u, dict)]
    if kind in ("polyasr_first_speaker", "asr_first_speaker"):
        return [u for u in units if _is_first_speaker_unit(u)]
    ordinary = [u for u in units if not _is_first_speaker_unit(u)]
    named = [u for u in ordinary
             if u.get("kind") == kind or (u.get("attributes") or {}).get("class") == kind]
    # A facade such as polyasr can name a service none of its units names.
    return named or (ordinary if kind in (node.get("kinds") or []) else [])


def _held_back(unit: dict, require: dict) -> bool:
    return _specialist_only(SimpleNamespace(attributes=unit.get("attributes") or {}), require)


def _matching_units(node: dict, kind: str, require: Optional[dict]) -> List[dict]:
    units = _serving_units(node, kind)
    if not require:
        return units
    return [u for u in units if not _held_back(u, require)
            and attrs_meet(u.get("attributes") or {}, require)]


def _room(view: dict, node: dict, kind: str,
          require: Optional[dict] = None) -> Optional[Tuple[float, float, float, str]]:
    """(free, evictable, need, unit kind) in bytes for loading the unit serving `kind`
    on the node's device, or None when nothing measured says.

    Uses only what the view measures: the device's free memory (`device_mem`,
    published by the node) plus the footprints of idle residents on the SAME
    device whose priority yields to the unit (the planner would evict them).
    No measurement, or the unit already resident, is no opinion (None): a guess
    must never remove a candidate.
    """
    free = (node.get("device_mem") or {}).get("free")
    # A process node publishes {"vram_bytes": n}; yakgrid-llm publishes the byte count
    # itself (2026-12-04: a dict-only read raised on every LLM route through a router).
    if isinstance(free, dict):
        free = free.get("vram_bytes")

    def measured(value):
        return type(value) in (int, float) and 0 <= value <= 2**64 - 1

    if not measured(free):
        return None
    serving = _matching_units(node, kind, require)
    if not serving or any(u.get("resident") for u in serving):
        return None

    # A busy tenant or one on another card can never fund this load. Keep
    # priorities separate: each possible load can reclaim a different set.
    device = node.get("device_id")
    idle = []
    for host in (view.get("hosts") or {}).values():
        for other in (host or {}).get("nodes") or []:
            if not device or other.get("device_id") != device:
                continue
            for u in other.get("units") or []:
                if isinstance(u, dict) and u.get("resident") and not u.get("busy"):
                    size = (u.get("footprint") or {}).get("vram_bytes")
                    if measured(size):
                        idle.append((u.get("priority", 100), size))

    # A single eligible unit with free room is enough. An unknown sibling
    # cannot establish an eviction or a refusal. For a proven shortfall,
    # report the closest fit, independent of the order of announcements.
    options = []
    unknown = False
    for unit in serving:
        need = (unit.get("footprint") or {}).get("vram_bytes")
        if not measured(need) or need == 0:
            unknown = True
            continue
        priority = unit.get("priority", 100)
        reclaim = sum(size for prio, size in idle if prio > priority)
        room = (float(free), float(reclaim), float(need), str(unit.get("kind")))
        key = (need > free, max(0, need - free - reclaim), need, room[3])
        options.append((key, room))
    if not options:
        return None
    _, best = min(options)
    return None if unknown and best[2] > free else best


def _classifier_displacement(host: dict, node: dict, require: Optional[dict]) -> Optional[str]:
    """A nominal cold load cannot price the wait for a conflicting resident.

    Readiness, free bytes and resident flags are sampled independently. Even
    when a cold node's old snapshot claims this unit is resident, one other
    tenant can make a clean start impossible. Never add reports across facades
    or treat the evidence as an admission refusal. The host owns that decision.
    """
    device = node.get("device_id")
    memory = node.get("device_mem")
    if not isinstance(device, str) or not device or not isinstance(memory, dict):
        return None

    def positive(value):
        return type(value) in (int, float) and 0 < value <= 2**64 - 1

    def size(unit):
        footprint = unit.get("footprint")
        return footprint.get("vram_bytes") if isinstance(footprint, dict) else None

    capacity = memory.get("capacity")
    if isinstance(capacity, dict):
        capacity = capacity.get("vram_bytes")
    serving = _matching_units(node, "llm", require)
    if not positive(capacity) or not serving or not all(positive(size(u)) for u in serving):
        return None
    need = min(size(u) for u in serving)
    own = {u.get("kind") for u in serving}
    # A single conflicting resident suffices. Names can repeat in reports.
    largest = 0
    for peer in host.get("nodes") or []:
        if peer.get("device_id") != device or peer.get("state", "fresh") != "fresh":
            continue
        for unit in peer.get("units") or []:
            if (not isinstance(unit, dict) or unit.get("resident") is not True
                    or not unit.get("kind") or unit["kind"] in own):
                continue
            held = size(unit)
            if positive(held):
                largest = max(largest, held)
    if largest and largest + need > capacity:
        return (f"competing resident ({largest} bytes) and eligible load "
                f"({need} bytes) exceed device capacity ({capacity} bytes)")
    return None


def cannot_fit(view: dict, node: dict, kind: str,
               require: Optional[dict] = None) -> Optional[str]:
    """Describe a proven shortfall, or leave admission to the host broker."""
    return _shortfall(_room(view, node, kind, require))


def _shortfall(room: Optional[Tuple[float, float, float, str]]) -> Optional[str]:
    if room is None:
        return None
    free, reclaim, need, unit_kind = room
    if free + reclaim >= need:
        return None
    gb = 1e9
    return (f"free {free / gb:.1f} GB + evictable {reclaim / gb:.1f} GB "
            f"< {need / gb:.1f} GB for {unit_kind}")


def _host_region(host: dict) -> Optional[str]:
    """A host's region, as its nodes declare it (the first that says).

    Hosts in the fleet view carry region on their NODE rows — one host, one
    region in practice, and a node that has not said is unknown, which a
    region vantage must not count as a member.
    """
    for node in host.get("nodes") or []:
        region = (node.get("region") or "").strip().lower()
        if region:
            return region
    return None


def _serves(node_row: dict, kind: str) -> bool:
    """Does this node host `kind`? Matches the node's own `kind` (`polyasr`) and
    its unit names (`asr`, `align`), because callers legitimately ask in both
    vocabularies and forcing one on them just moves the mapping somewhere it is
    less visible."""
    if not kind:
        return True
    kinds = {k for k in (node_row.get("kinds") or []) if k}
    units = [u for u in (node_row.get("units") or []) if isinstance(u, dict)]
    kinds |= {u.get("kind") for u in units if u.get("kind")}
    if kind in ("polyasr_first_speaker", "asr_first_speaker") and any(_is_first_speaker_unit(u) for u in units):
        return True
    return kind in kinds


def warm_for(node: dict, kind: str,
             require: Optional[Dict[str, Any]] = None) -> Optional[bool]:
    """Is this node holding something that can serve `kind` RIGHT NOW?

    `True` it is, `False` it provably is not, and `None` when the node does not
    publish enough to say — which is treated as warm, so a node that predates
    per-unit attributes behaves exactly as it does today.

    READY IS PER-NODE; RESIDENCY IS PER-UNIT, and conflating them is what this
    answers. Measured on node-a 2026-09-23: `node-a-gpu0`
    reported `ready: true` while the only unit resident on it was a 0.6B
    embedder. It advertises `kinds: ['llm']`, it sorts first, and it has no vLLM
    of its own — so it won every `kind=llm` lookup and forwarded each request
    upstream through a serialising proxy. Single calls answered in 0.9 s and
    every external check said healthy; at 25 concurrent, p50 was 7.5 s and 10 of
    25 blew an 8 s deadline. The node was warm. It was not warm FOR LLM.

    The same holds one level down: with `require`, the resident unit must meet
    it. A node whose resident 27B serves a 24K window is not warm for a request
    that needs 131K — the unit that can serve it there is cold, and calling the
    node warm hands it the request ahead of a fleet where the right unit
    costs the same load and evicts nothing anyone is using.
    """
    units = node.get("units")
    if not isinstance(units, list) or not units:
        return None
    flags = [u.get("resident") for u in units if isinstance(u, dict)]
    if flags and all(f is False for f in flags):
        # Every unit says it is NOT resident: the node holds nothing, so it is not
        # warm for anything, classed or not. Treating this as "unknown, so warm"
        # ranked a cold, unclassed polyasr facade (zz-joe, Canada) ahead of honest
        # cold cn nodes for every cn dictation, 2026-12-04.
        return False
    if kind in ("polyasr_first_speaker", "asr_first_speaker"):
        return any(u.get("resident") for u in _matching_units(node, kind, require))
    if not any(isinstance(u, dict) and (u.get("attributes") or {}).get("class") for u in units):
        return None                      # nothing to judge on
    return any(u.get("resident") for u in _matching_units(node, kind, require))


def _unit_evidence(node: dict, kind: str, require: Optional[Dict[str, Any]],
                   prefer: Optional[List[Dict[str, Any]]], now: float):
    """The inventory `prefer` should read for this node: the BEST unit that can
    serve the request, when the node publishes per-unit evidence.

    A node's `inventory["units"]` maps unit name to that unit's own `prefer`
    inventory (`{"llm": {"decode_tok_s": observation, ...}}`). Speed is a fact
    about a unit on its hardware, not about a node: a node holding a fast 27B
    and a slow 125B has no single decode rate, and averaging them would rank it
    for neither. Only units meeting `require` count, and among them the one
    with the best preference key — the unit the node would choose. Falls back
    to the node-level inventory (a node that predates per-unit evidence)."""
    inv = node.get("inventory") if isinstance(node.get("inventory"), dict) else None
    per_unit = (inv or {}).get("units")
    # Also without a `prefer`: the finish-time rule prices a full warm unit
    # against a cold one from these per-unit figures (queue, load, decode).
    if not isinstance(per_unit, dict):
        return inv
    best = None
    for u in _matching_units(node, kind, require):
        unit_inv = per_unit.get(u.get("kind"))
        if not isinstance(unit_inv, dict):
            continue
        key, _ = preference_key(unit_inv, prefer or [], now)
        # Equal preference: the resident unit is the one the node would serve.
        key = (key, 0 if u.get("resident") else 1)
        if best is None or key < best[0]:
            best = (key, unit_inv)
    return best[1] if best else inv


_CMPS = (">=", "<=", "!=", ">", "<")

# A row eliminated by the caller's region policy starts with this, so a reader
# (and the /fleet/rank `region_policy.rejected` list) can tell it from other filters.
REGION_FILTERED = "filtered: by region policy: "


def _clause_meets(attributes: Dict[str, Any], key: str, want: Any) -> bool:
    """One `require` clause against one unit's attributes: the shared evaluator
    (livestack_node.requirements), so the ranker and the planner cannot disagree."""
    return clause_meets(attributes, key, want)


def _render_clause(key: str, want: Any) -> str:
    """One clause as a reader writes it: `context_len>=131072`, `class=llm`."""
    op = next((c for c in _CMPS if key.endswith(c)), "")
    name = (key[: -len(op)] if op else key).strip()
    return f"{name}{op or '='}{want}"


def _requirement_gap(node: dict, kind: str, require: Dict[str, Any]) -> Optional[str]:
    """The clauses that kept this node out, rendered for a reason line — or
    None when some ONE unit meets every clause.

    One unit must meet them all: a node whose small `llm` unit sits beside an
    embedder that happens to declare a long context is not a long-context LLM,
    and clauses spread across units is exactly the accident the per-unit
    conjunction refuses. The reason names the clause no unit could meet (the
    first, in stated order) and falls back to naming the whole ask when the
    failure only shows across units.
    """
    units = _serving_units(node, kind)
    # A specialist unit (`trial`, `ocr`, ...) answers only demand that names its
    # specialism: the planner's rule, applied here too, or the router forwards
    # generic demand to a node that refuses it (a trial LLM, 2026-12-19).
    held = [u for u in units if _held_back(u, require)]
    if units and len(held) == len(units):
        names = sorted({a for u in held for a, v in (u.get("attributes") or {}).items()
                        if a in _SPECIALIST_ATTRS and v not in (None, False, "false", "0", "no")})
        return f"specialist-only units ({', '.join(names)}) the need does not name"
    units = [u for u in units if u not in held]
    misses = [{key for key, want in require.items()
               if not _clause_meets(u.get("attributes") or {}, key, want)}
              for u in units] or [set(require)]
    if not all(misses):                      # some unit met every clause
        return None
    no_unit_met = set.intersection(*misses)
    named = [key for key in require if key in no_unit_met] or list(require)
    return ", ".join(_render_clause(key, require[key]) for key in named)


# Preferences that make a request a question about TIME TO AN ANSWER, the only
# ones that can justify paying a model load to get a faster unit.
_SPEED_METRICS = frozenset({"llm.decode_tok_s", "llm.first_token_ms"})
# Below this measured decode rate a warm unit has collapsed: a healthy one here does 40 to
# 130 tok/s. 2026-12-23, xc-tower-ubuntu: a 35B model partly in host RAM fell to 1.6 tok/s
# beside agent builds and, being near with a free slot, kept its requests for 25 minutes
# each while the same model did 67 tok/s on another host.
SLOW_DECODE_TOK_S = 10.0
# An answer finished sooner than this is not worth moving, however slow the unit.
SLOW_ANSWER_S = 5.0


def _measured(inventory: Optional[Dict[str, Any]], metric: str,
              now: float) -> Optional[float]:
    value, _ = observation(inventory, {"metric": metric, "min_samples": 1}, now)
    return value


# This many recent samples set a PRICE; one stalled request must not.
RECENT_MIN_SAMPLES = 3


def current_decode(inventory: Optional[Dict[str, Any]], now: float) -> Optional[float]:
    """Tokens/s this unit does at its present load, else its solo rate, else None."""
    value, _ = observation(inventory, {"metric": "llm.decode_recent_tok_s",
                                       "min_samples": RECENT_MIN_SAMPLES}, now)
    return value if value is not None else _measured(inventory, "llm.decode_tok_s", now)


def _current_first_token_ms(inventory: Optional[Dict[str, Any]], now: float) -> Optional[float]:
    value, _ = observation(inventory, {"metric": "llm.first_token_recent_ms",
                                       "min_samples": RECENT_MIN_SAMPLES}, now)
    return value if value is not None else _measured(inventory, "llm.first_token_ms", now)


# A rejected unit gets no traffic, so nothing re-measures it. Evidence older than this
# rejects nobody: the next request is served there, and its speed decides the ones after.
FLOOR_EVIDENCE_S = 600.0


def _floor_evidence(inventory: Optional[Dict[str, Any]], now: float) -> Optional[float]:
    """The unit's measured tokens/s if it is recent enough to reject by."""
    llm = (inventory or {}).get("llm") or {}
    for metric in ("decode_recent_tok_s", "decode_tok_s"):
        have = _measured(inventory, f"llm.{metric}", now)
        if have is not None and now - llm[metric]["measured_at"] <= FLOOR_EVIDENCE_S:
            return have
    return None


def below_floor(units: Iterable[dict], inventories: Dict[str, Any], require: Optional[Dict[str, Any]],
                now: float) -> Dict[str, str]:
    """{unit kind: why} for ONE node's units that miss the caller's `decode_tok_s>=` floor.

    Never measured, or not lately, is not slow. But a unit without evidence is held to that
    of a unit of the SAME model beside it: the long-context copy of a model just measured too
    slow is no faster, and loading it evicts the one that is warm."""
    floors = [(k, w) for k, w in (require or {}).items() if split_key(k)[0] in MEASURED]
    if not floors:
        return {}
    units = list(units)
    model = {u.get("kind"): (u.get("attributes") or {}).get("model") for u in units}
    own = {kind: _floor_evidence(inventories.get(kind), now) for kind in model}
    out = {}
    for kind, have in own.items():
        beside = "" if have is not None else " by the same model beside it"
        if have is None and model[kind]:
            have = max((v for k, v in own.items() if v is not None and model[k] == model[kind]), default=None)
        for key, want in floors if have is not None else ():
            if have < want or (split_key(key)[1] == ">" and have == want):
                out[kind] = f"{_render_clause(key, want)}: measured {have:g} tok/s{beside}"
                break
    return out


def _drop_slow_units(node: dict, kind: str, require: Optional[Dict[str, Any]],
                     now: float) -> "tuple[dict, Optional[str]]":
    """The node without its units under the floor, and why when none is left to serve."""
    per_unit = (node.get("inventory") or {}).get("units") if isinstance(node.get("inventory"), dict) else None
    if not isinstance(per_unit, dict):
        return node, None
    slow = below_floor(node.get("units") or [], per_unit, require, now)
    serving = [u.get("kind") for u in _matching_units(node, kind, require)]
    why = next((slow[k] for k in serving if k in slow), None)
    if why is None:
        return node, None
    if all(k in slow for k in serving):
        return node, why
    return {**node, "units": [u for u in node.get("units") or [] if u.get("kind") not in slow]}, None


def _saturated(inventory: Optional[Dict[str, Any]]) -> bool:
    """No free slot: every slot in flight, or anything waiting. Unknown is not full."""
    q = (inventory or {}).get("queue") or {}
    cap = q.get("max_concurrent")
    return bool(q.get("waiting")) or (isinstance(cap, int) and cap > 0
                                      and (q.get("in_flight") or 0) >= cap)


def _service_observation(inventory: Optional[dict], now: float, field_name: str, cohort: str):
    """Match measured slot time to the model priced by the decode observation."""
    llm = (inventory or {}).get("llm")
    timing = llm.get(field_name) if isinstance(llm, dict) else None
    decode = llm.get("decode_tok_s") if isinstance(llm, dict) else None
    if not isinstance(timing, dict) or not isinstance(decode, dict):
        return None
    count, measured, ttl = (timing.get(k) for k in ("sample_count", "measured_at", "ttl_s"))
    value = timing.get("value")
    revision = timing.get("model_revision")
    if (type(count) is not int or not 12 <= count <= 96 or
            type(measured) not in (int, float) or type(ttl) not in (int, float) or
            not 0 < ttl <= 900 or not now - ttl < measured <= now or
            timing.get("cohort") != cohort or
            not isinstance(revision, str) or not revision.strip() or revision != decode.get("model_revision") or
            type(value) not in (int, float) or not 0 < value < float("inf")):
        return None
    if cohort == "routed_bounded_200":
        # Only a fresh, dated decode reading can identify this generation price.
        at, age, n = (decode.get(k) for k in ("measured_at", "ttl_s", "sample_count"))
        if (type(at) not in (int, float) or type(age) not in (int, float)
                or not 0 < age < float("inf") or not now - age < at <= now
                or type(n) is not int or n < 1):
            return None
    return value, count


def _unique_warm_inventory(node, require, inventory):
    """The receiver may take the least queued matching resident, independently of preferences."""
    source = node.get("inventory")
    units = source.get("units") if isinstance(source, dict) else None
    if not isinstance(units, dict) or not isinstance(inventory, dict):
        return False
    warm = [u for u in _matching_units(node, "llm", require) if u.get("resident") is True]
    return len(warm) == 1 and units.get(warm[0].get("kind")) is inventory


def finish_estimate(inventory: Optional[Dict[str, Any]], tokens: int, cold: bool,
                    now: float, *, single_classifier: bool = False,
                    bounded_generation: bool = False) -> Optional[Dict[str, float]]:
    """Expected seconds until a `tokens`-long answer is finished here:
    load (cold only) + first token + tokens / decode rate — or None when any
    term this target needs was never measured. Silence never becomes a
    default: an unpriced target is not compared on price at all.

    First token missing counts as 0 rather than None: it is a fraction of a
    second beside a load and a decode, and a unit that published a decode rate
    but no first-token figure (an older engine) is still priceable. For a
    single classification, a higher measured service time can replace first
    token plus decode when prompt processing dominates the cost. For warm
    bounded text, the service p90 can price answers shorter than the cap."""
    decode = current_decode(inventory, now)
    if not decode or decode <= 0:
        return None
    load = 0.0
    if cold:
        load = _measured(inventory, "llm.load_s", now)
        if load is None:
            return None
    first = (_current_first_token_ms(inventory, now) or 0.0) / 1000.0
    queue = (inventory or {}).get("queue") or {}
    wait = max(0.0, float(queue.get("estimated_wait_s") or 0.0))
    service = first + tokens / decode
    evidence = {}
    if single_classifier and tokens == 1:
        sample = _service_observation(inventory, now, "classifier_service_s", "routed_single_classifier")
        if sample and 2 * service < sample[0]:
            service, evidence["classifier_samples"] = sample
    elif (bounded_generation is True and not cold and not single_classifier
          and type(tokens) is int and tokens == 200):
        sample = _service_observation(inventory, now, "bounded_generation_s", "routed_bounded_200")
        if sample and 2 * sample[0] < service:
            # Slot time includes the prompt and first token. Queue time stays separate.
            service, evidence["generation_samples"] = sample
    total = wait + load + service
    return {"finish_s": round(total, 1), "load_s": round(load, 1),
            "estimated_wait_s": round(wait, 1), "estimated_service_s": round(service, 3 if evidence else 1),
            "decode_tok_s": decode, **evidence}


def slow_answer_s(inventory: Optional[Dict[str, Any]], tokens: Optional[int],
                  now: float) -> Optional[float]:
    """Seconds a `tokens`-long answer takes on a unit MEASURED to have collapsed
    (under SLOW_DECODE_TOK_S), or None: healthy, never measured, or an answer so
    short that the slowness does not show."""
    decode = current_decode(inventory, now)
    if not decode or decode >= SLOW_DECODE_TOK_S or not tokens:
        return None
    seconds = tokens / decode
    return round(seconds, 1) if seconds > SLOW_ANSWER_S else None


def fast_but_unavailable(result: dict, now: float) -> List[str]:
    """Targets that meet the request and were measured fast, but cannot take it at
    this moment (no room on the card, a lease, cold). Region, requirement and
    unreachable rows are not among them: waiting does not change those."""
    passing = ("filtered: device cannot fit", "filtered: device busy", "filtered: not ready")
    return [c.target_id for c in result.get("candidates") or []
            if c.outcome == "filtered" and c.reason.startswith(passing)
            and (current_decode(c.inventory, now) or 0) >= SLOW_DECODE_TOK_S]


def _queue_offer(target: RankedTarget) -> dict:
    """Read the unit's urgency-adjusted queue, after accounting for local sends.

    A full queue may quote zero seconds after a completion. Only observed
    headroom establishes that a request of this urgency can start now.
    """
    q = (target.inventory or {}).get("queue") or {}
    if not isinstance(q, dict):
        return {}
    wait = q.get("estimated_wait_s")
    cap, used, waiting = (q.get(k) for k in ("max_concurrent", "in_flight", "waiting"))
    if (type(wait) not in (int, float) or not 0 <= wait <= 2**53
            or not all(type(n) is int and n >= 0 for n in (cap, used, waiting)) or not cap):
        return {}
    return {"estimated_wait_s": wait,
            "slot_available": used < cap and waiting == 0 and wait == 0}


def _prefer_admission(ordered, offers, budget, sampled, now):
    """Move one immediately usable model first, leaving hard filters intact."""
    if (len(ordered) < 2 or type(sampled) not in (float, int) or not 0 <= now - sampled <= 10
            or not all(offers[t.target_id] for t in ordered)
            or offers[ordered[0].target_id]["estimated_wait_s"] <= budget):
        return None
    for i, target in enumerate(ordered[1:], 1):
        if offers[target.target_id]["slot_available"]:
            ordered.insert(0, ordered.pop(i))
            return target.target_id
    return None


def rank(view: dict, kind: str, vantage: str = "direct",
         now: Optional[float] = None, ttl_s: float = DEFAULT_TTL_S,
         prefer: Optional[List[Dict[str, Any]]] = None,
         require: Optional[Dict[str, Any]] = None,
         expected_tokens: Optional[int] = None,
         allow_regions: Optional[List[str]] = None,
         allow_unknown_region: bool = False,
         max_wait_s: Optional[float] = None, single_classifier: bool = False,
         bounded_generation: bool = False) -> dict:
    """Order the fleet's nodes for one `(kind, vantage)`.

    `allow_regions` is the caller's region policy and is applied HERE, before
    warm/cold is decided: a warm node in a forbidden region must not suppress a
    cold one in an allowed region (the "warm first" rule below would otherwise
    empty the list, then a post-filter would find nothing). A filtered row names
    the clause. A node with no declared region is excluded unless
    `allow_unknown_region`; silence is not a match.

    `max_wait_s` is the caller's explicit allowance for the queue alone.
    It can change first placement only when a fresh, measured warm slot is
    available and the fastest warm worker's queue would exceed that limit.

    `require` is the request's hard clause map (`{"class": "llm",
    "context_len>=": 131072}` — the planner's `Request.requires` language),
    matched against each node's declared unit attributes. A target some unit
    cannot satisfy is eliminated with a `filtered` row naming the clause:
    capability is not policy (that is `regions`) and not a preference (that is
    `prefer`) — it is what the work NEEDS, and a warm node that cannot serve it
    must never be the fallback it becomes on distance alone.

    `expected_tokens` turns on the FINISH-TIME RULE for a request whose
    `prefer` asks for speed: a cold target that would finish a
    `expected_tokens`-long answer sooner than every warm one, its MEASURED load
    included, competes with them (see the comment at "Warm first").

    Returns every candidate, winner and losers alike, each with the reason it
    landed where it did — the response takes the `ranked`/`chosen` rows and the
    ledger takes all of them.
    """
    now = time.time() if now is None else now
    allow_regions = sorted({r.strip().lower() for r in allow_regions or [] if r.strip()}) or None
    rows: List[RankedTarget] = []
    eligible: List[RankedTarget] = []
    # Fresh, serving this kind, and holding nothing yet. Used only when no warm
    # node exists: a cold node costs a load, and a load beats "no target".
    cold: List[RankedTarget] = []
    # Nodes measured to need an eviction before loading `kind`, and to have free room for it.
    evicting: set = set()
    roomy: set = set()
    displacement: Dict[str, str] = {}
    overlaps: Dict[str, float] = {}
    measured_generation = set()

    for host_id, host in sorted((view.get("hosts") or {}).items()):
        for node in host.get("nodes") or []:
            peer = node.get("peer", "")
            target_id = peer[: -len("/livestack")] if peer.endswith("/livestack") else peer
            dist = distance_to(view, host_id, node, vantage)
            band = distance_band(dist)
            node, too_slow = _drop_slow_units(node, kind, require, now)
            load = node.get("load") if isinstance(node.get("load"), dict) else None
            common = dict(
                target_id=target_id, node=peer, host_id=host_id,
                region=node.get("region"),
                device_id=node.get("device_id"), state=node.get("state", "mia"),
                inventory=_unit_evidence(node, kind, require, prefer, now),
                ready=bool(node.get("ready")), distance_ms=dist,
                distance_band=band, load=load,
                inputs_at=view.get("generated_at"),
            )
            event = node.get("router_classifier_overlap")
            if kind == "llm" and single_classifier is True and expected_tokens == 1 and isinstance(event, dict):
                age, name = event.get("seconds"), event.get("unit")
                units = ((node.get("inventory") or {}).get("units") or {})
                if (type(age) in (int, float) and 5 < age <= 60 and isinstance(name, str)
                        and isinstance(units, dict) and units.get(name) is common["inventory"]):
                    overlaps[target_id] = age
            # Filters, in the order a reader would ask them. The FIRST rule that
            # eliminates a candidate is the reason recorded, because "it was also
            # far away" is not why it lost.
            if not _serves(node, kind):
                rows.append(RankedTarget(outcome="filtered",
                                         reason=f"filtered: does not host {kind}",
                                         **common))
                continue
            if allow_regions:
                reg = (node.get("region") or "").strip().lower() or None
                if reg is None and not allow_unknown_region:
                    rows.append(RankedTarget(outcome="filtered",
                                             reason=f"{REGION_FILTERED}no region declared",
                                             **common))
                    continue
                if reg is not None and reg not in allow_regions:
                    rows.append(RankedTarget(
                        outcome="filtered",
                        reason=f"{REGION_FILTERED}region {reg}, wanted {'/'.join(sorted(allow_regions))}",
                        **common))
                    continue
            # What the request NEEDS. Applied before the health rules because
            # "can it serve this at all" is the question a reader asks first —
            # and it gates the cold path too: a node whose declared units fail
            # the clause can never serve it, however willing a load would be.
            if require:
                gap = _requirement_gap(node, kind, require)
                if gap:
                    rows.append(RankedTarget(
                        outcome="filtered",
                        reason=f"filtered: no unit satisfies {gap}",
                        **common))
                    continue
            if too_slow:
                rows.append(RankedTarget(outcome="filtered", reason=f"filtered: too slow ({too_slow})", **common))
                continue
            if node.get("state") != "fresh":
                rows.append(RankedTarget(
                    outcome="filtered",
                    reason=f"filtered: state={node.get('state')}"
                           + (f" ({node['last_error'][:80]})" if node.get("last_error") else ""),
                    **common))
                continue
            if node.get("device_busy"):
                # An exclusive lease holds the device: the node cannot serve and
                # cannot load either, so unlike "no unit resident" it is never
                # the cold fallback, even as the only candidate.
                rows.append(RankedTarget(
                    outcome="filtered",
                    reason=f"filtered: device busy ({str(node['device_busy'])[:120]})",
                    **common))
                continue
            # An announcement and a successful residence read can outlive
            # the descriptor that reports an exclusive hold. These observer
            # gaps say nothing about permission to load. A completed cold
            # descriptor can still omit load and report ready=False.
            detail = node.get("detail")
            if kind == "llm" and detail in ("capability_pending", "capability_failed",
                                             "capability_unavailable"):
                rows.append(RankedTarget(outcome="filtered", reason=f"filtered: {detail}",
                                         **common))
                continue
            # A serving fence applies before queue admission, even for a
            # resident model. Exclude the endpoint only with positive
            # evidence for every unit that could serve this exact request.
            if kind == "llm":
                matching = _matching_units(node, kind, require)
                if matching and all(u.get("fenced") is True for u in matching):
                    rows.append(RankedTarget(outcome="filtered",
                                             reason="filtered: all matching llm units fenced",
                                             **common))
                    continue
            room = _room(view, node, kind, require)
            short = _shortfall(room)
            if short:
                # The device cannot hold the unit now, even if every lower-priority
                # idle resident on it left: a load would be refused, so the node is
                # not a cold fallback either. 2026-12-04: zz-tower0's card was held
                # by a training run and every cn dictation was refused there first.
                rows.append(RankedTarget(
                    outcome="filtered",
                    reason=f"filtered: device cannot fit {kind} now ({short})",
                    **common))
                continue
            if room is not None:
                (roomy if room[0] >= room[2] else evicting).add(target_id)
            ready = node.get("ready")
            cold_unit = not ready or warm_for(node, kind, require) is False
            if cold_unit and kind == "llm" and single_classifier is True and expected_tokens == 1:
                conflict = _classifier_displacement(host, node, require)
                if conflict:
                    displacement[target_id] = conflict
            if not ready:
                # HELD BACK, NOT DISCARDED. For a node whose model loads on
                # demand, "no unit resident" means cold, not broken — it will
                # load when asked. Dropping it outright made the first request
                # after an idle eviction unroutable, so nothing could ever warm
                # it: measured on node-a 2026-09-18, a restarted
                # polytts left attune failing every item with `no polytts
                # target in na` while the node sat there, healthy and empty.
                cold.append(RankedTarget(
                    outcome="ranked",
                    reason=f"cold ({node.get('detail') or 'no unit resident'})",
                    **common))
                continue
            # Warm for SOMETHING is not warm for THIS. A node holding only an
            # embedding model is cold for `llm` however ready it reports, and
            # the existing "warm first, always" rule below then keeps it out of
            # the running whenever a genuinely warm node exists.
            if cold_unit:
                held = ", ".join(sorted(
                    u.get("kind", "?") for u in (node.get("units") or [])
                    if isinstance(u, dict) and u.get("resident"))) or "nothing"
                cold.append(RankedTarget(
                    outcome="ranked",
                    reason=f"cold (no {kind} unit resident; holding {held})",
                    **common))
                continue
            if (kind == "llm" and bounded_generation is True and expected_tokens == 200
                    and _unique_warm_inventory(node, require, common["inventory"])):
                measured_generation.add(target_id)
            eligible.append(RankedTarget(outcome="ranked", reason="", **common))

    # Warm first — UNLESS THE LOAD PAYS FOR ITSELF IN THIS ANSWER. A cold node
    # is otherwise a candidate only when there is no warm one anywhere:
    # preferring it would pay a model load to avoid a few milliseconds of
    # distance. But a caller that asked for speed asked for the answer SOONER,
    # and a 4K-token answer at 116 tok/s after a 12 s load (47 s) beats the
    # same answer at 41 tok/s on a warm card (100 s). So, for a speed
    # preference, every target is priced by `finish_estimate` and a cold one
    # that beats EVERY warm one joins them. Each term must be measured, warm
    # and cold alike; one unpriced warm target and the old rule stands, since
    # "faster than something we cannot price" is not a finding. This prices
    # ONE answer: it does not count the requests that follow onto the loaded
    # unit, nor what an eviction there costs its other users.
    #
    # A FULL WARM TARGET IS PRICED TOO (2026-11-25). Without a speed clause the
    # rule above never ran, so a saturated unit kept every indifferent request
    # in its queue while the same model sat unloaded elsewhere: node-g's 2
    # slots held the fleet's whole llm and Jev traffic, one of them a ~60 s
    # reasoning call, beside a node-h that loads the model in a measured 4 s.
    # When any warm candidate has no free slot, every target is priced and
    # ordered by finish time, waits included, so a request goes where it
    # finishes first. Unpriced still means the old rule.
    saturated = [t.target_id for t in eligible if _saturated(t.inventory)]
    # A COLLAPSED WARM TARGET IS PRICED TOO (2026-12-23), free slot or not: near and
    # idle says nothing about an answer that takes 25 minutes.
    slow = kind == "llm" and any(slow_answer_s(t.inventory, expected_tokens, now) for t in eligible)
    speed = bool(expected_tokens and expected_tokens > 0
                 and (saturated or slow
                      or any(isinstance(c, dict) and c.get("metric") in _SPEED_METRICS
                             for c in (prefer or []))))
    finish: Dict[str, Optional[Dict[str, float]]] = {}
    if speed:
        pricing = {"single_classifier": kind == "llm" and single_classifier is True}
        for t in eligible:
            est = finish_estimate(t.inventory, expected_tokens, False, now, **pricing,
                                  bounded_generation=t.target_id in measured_generation)
            # Two unanswered warm calls can outlive the last successful
            # sample. Use their overlap as a floor, never an extra queue
            # charge. A free slot, unknown price or cold load cannot use it.
            age = overlaps.get(t.target_id)
            if (age and est and t.target_id in saturated and _queue_offer(t)
                    and round(age, 1) > est["finish_s"]):
                est.update(finish_s=round(age, 1), classifier_overlap_s=round(age, 1))
            finish[t.target_id] = est
        for t in cold:
            if t.target_id not in displacement:
                finish[t.target_id] = finish_estimate(t.inventory, expected_tokens, True, now, **pricing)
    warm_count = len(eligible)
    best_warm = None
    if speed and eligible and cold and all(finish[t.target_id] for t in eligible):
        best_warm = min(finish[t.target_id]["finish_s"] for t in eligible)
        beats = [c for c in cold if finish.get(c.target_id)
                 and finish[c.target_id]["finish_s"] < best_warm]
        eligible += beats
        cold = [c for c in cold if c not in beats]
    # SPEECH DOES NOT CROSS AN OCEAN TO SAVE A SHORT LOAD. When every warm copy is
    # measured far, a near cold node with measured free room competes, and the distance
    # band puts it first; the warm ones stay behind it as the fallback. 2026-12-20: a
    # 2 s clip went to a "warm" engine 955 ms away that had just unloaded and took 45 s;
    # the near machine it passed over served the next one cold in 1.8 s. Not for other
    # kinds: a chat model's load is far longer than the distance it would save.
    near_cold: set = set()
    if (kind in _SPEECH_KINDS and eligible
            and all(t.distance_band in _FAR_BANDS for t in eligible)):
        near = [c for c in cold if c.distance_band in _NEAR_BANDS and c.target_id in roomy]
        near_cold = {c.target_id for c in near}
        eligible += near
        cold = [c for c in cold if c not in near]
    if not eligible and cold:
        eligible = cold
        cold = []
    # A BACKED-UP VOICE NAMES ITS COLD COPIES TOO. When every warm copy of a TTS engine
    # has a deep queue, the cold ones are listed BEHIND the warm ones: the choice does
    # not change, but a caller with many lines, or one that was refused, has somewhere
    # to go. 2026-12-23: 2,704 lines queued 8 deep on one 8 GB card while four other
    # hosts with the same engine were filtered as "not ready". Whether a cold host has
    # room stays its own broker's call; a proven shortfall was filtered above.
    spill: set = set()
    if (kind in _TTS_KINDS and eligible and cold
            and all(isinstance((t.load or {}).get("in_flight"), (int, float))
                    and t.load["in_flight"] >= TTS_DEEP_QUEUE for t in eligible)):
        spill = {c.target_id for c in cold}
        eligible += cold
        cold = []
    def _held_back(c: RankedTarget) -> str:
        est = finish.get(c.target_id)
        if c.target_id in displacement:
            return f"filtered: not ready ({c.reason}); finish unpriced: {displacement[c.target_id]}"
        if best_warm is None:
            return f"filtered: not ready ({c.reason})"
        if not est:
            return (f"filtered: not ready ({c.reason}); its finish time is "
                    f"unpriced (no measured load or decode rate)")
        return (f"filtered: not ready ({c.reason}); finish≈{est['finish_s']}s "
                f"with its {est['load_s']}s load, not sooner than warm "
                f"{best_warm}s")

    rows.extend(RankedTarget(**{**c.__dict__, "outcome": "filtered",
                                "finish_s": (finish.get(c.target_id) or {}).get("finish_s"),
                                "reason": _held_back(c)})
                for c in cold)

    lv = {t.target_id: load_value(t.load) for t in eligible}

    preference_receipts = {}

    # Which of the candidates is cold, so the answer says the caller is paying
    # for a model load rather than presenting it as an ordinary placement.
    cold_ids = {t.target_id for t in eligible if t.reason.startswith("cold")}
    # Once a cold target is in the running, the order IS the finish time: the
    # preference key compares decode rates and would ignore the load it pays.
    # Unpriced targets sort after priced ones.
    by_finish = bool(speed and (cold_ids or saturated or slow))
    # All cold: prefer a measured free fit to a displacement across bands.
    # Missing evidence by itself cannot establish a competing load.
    clear_fit = bool((cold_ids & roomy) - displacement.keys())

    def key(t: RankedTarget):
        v = lv[t.target_id]
        pref_key, receipt = preference_key(t.inventory, prefer or [], now)
        preference_receipts[t.target_id] = receipt
        est = finish.get(t.target_id) if by_finish else None
        # Distance band, then busy, BEFORE preferences (owner rule, 2026-11-04;
        # benchday openspec `asr-rank-distance-first`). A preference such as
        # `asr.streaming=native` only breaks a tie between candidates in the
        # SAME band — "roughly equally close" — and never pays an ocean to get
        # it: with it ahead of the band, every Nanjing dictation started on the
        # Vaughan tower, ~1.3 s away, over an idle engine 20 ms away.
        # Within a band, a cold node with free room before one that must evict for it:
        # the eviction costs its tenant a reload, and a tenant still in its serve grace
        # refuses it (2026-12-20: a dictation went first to a card an LLM kept full).
        # Like a preference it never pays an ocean.
        return (clear_fit and t.target_id in displacement,
                (0, est["finish_s"]) if est else (1, 0.0) if by_finish else (),
                t.target_id in spill,
                _BAND_ORDER.get(t.distance_band, 4),
                t.target_id in cold_ids and t.target_id in evicting,
                _load_tier(t.load),
                pref_key,
                0 if v is not None else 1,      # an opinion outranks silence
                v if v is not None else 0.0,
                t.target_id)

    eligible.sort(key=key)
    offers = {}
    promoted = None
    if kind == "llm" and type(max_wait_s) in (int, float) and 0 <= max_wait_s <= 3600:
        offers = {t.target_id: _queue_offer(t) for t in eligible if t.target_id not in cold_ids}
        if by_finish and not cold_ids and all(finish.get(t.target_id) for t in eligible):
            promoted = _prefer_admission(eligible, offers, max_wait_s, view.get("generated_at"), now)
        for tid, offer in offers.items():
            if finish.get(tid):
                offer["estimated_service_s"] = finish[tid]["estimated_service_s"]
    out: List[RankedTarget] = []
    for i, t in enumerate(eligible):
        v = lv[t.target_id]
        why = f"band{t.distance_band}"
        if t.distance_ms is not None:
            why += f" ({t.distance_ms:.0f}ms)"
        if v is None:
            why += "; load: no opinion"
        else:
            bits = []
            if t.load.get("in_flight") is not None:
                bits.append(f"in_flight={t.load['in_flight']}")
            if t.load.get("pressure") is not None:
                bits.append(f"pressure={t.load['pressure']}")
            why += "; " + ", ".join(bits) if bits else f"; load={v:.2f}"
        est = finish.get(t.target_id)
        if t.target_id in cold_ids:
            why = (f"cold, and its load pays for itself: finish≈{est['finish_s']}s "
                   f"(load {est['load_s']}s + {expected_tokens} tok at "
                   f"{est['decode_tok_s']} tok/s); {why}"
                   if est and warm_count else
                   f"cold, and every warm {kind} is far; {why}" if t.target_id in near_cold
                   else f"cold, and every warm {kind} is queued; {why}" if t.target_id in spill
                   else f"cold, and the only {kind}; {why}")
        elif by_finish and est:
            why = f"finish≈{est['finish_s']}s at {est['decode_tok_s']} tok/s; {why}"
        if est and "classifier_samples" in est:
            why += f"; classifier service≈{est['estimated_service_s']}s ({est['classifier_samples']} samples)"
            offers.setdefault(t.target_id, {}).update(
                estimated_service_s=est["estimated_service_s"], classifier_samples=est["classifier_samples"])
        if est and "generation_samples" in est:
            why += f"; bounded service p90≈{est['estimated_service_s']}s ({est['generation_samples']} samples)"
            offers.setdefault(t.target_id, {}).update(
                estimated_service_s=est["estimated_service_s"], generation_samples=est["generation_samples"])
        if est and "classifier_overlap_s" in est:
            why += f"; two unanswered warm classifications for {est['classifier_overlap_s']}s"
            offers.setdefault(t.target_id, {})["classifier_overlap_s"] = est["classifier_overlap_s"]
        if t.target_id in displacement:
            why += f"; finish unpriced: {displacement[t.target_id]}"
        if t.target_id in cold_ids and t.target_id in evicting:
            why += "; must evict to load"
        if promoted == t.target_id:
            why += f"; free slot within {max_wait_s:g}s queue budget"
        receipt = preference_receipts.get(t.target_id, [])
        if receipt:
            decisive = next((p for p in receipt if p.get("matched") or p.get("comparable")), None)
            # Appended, not prefixed: a cold target's reason must keep starting
            # with "cold" — fleet_route.choose reads that to set expect=cold.
            why += f"; preference={decisive or 'no opinion'}"
        out.append(RankedTarget(**{**t.__dict__, "preferences": receipt,
                                   "finish_s": est["finish_s"] if est else None,
                                   "rank": i + 1,
                                   "outcome": "chosen" if i == 0 else "ranked",
                                   "reason": why}))

    all_rows = out + rows
    chosen = out[0].target_id if out else None
    return {
        "kind": kind,
        "vantage": vantage,
        # WHICH vantage answered. A caller that asked for region:na (or a
        # relay) gets the region's/relay's own measurements back — this field
        # is the receipt, so a ranking is never silently re-based onto the
        # fleet broker's own vantage by a path that ignored the ask.
        "vantage_used": vantage,
        "generated_at": now,
        "ttl_s": ttl_s,
        "prefer": prefer or [],
        "chosen": chosen,
        "reason": _summary(out, rows, kind, vantage, require),
        "targets": [{**t.to_wire(), **offers.get(t.target_id, {})} for t in out],
        "candidates": all_rows,
    }


def _summary(out: List[RankedTarget], filtered: List[RankedTarget],
             kind: str, vantage: str,
             require: Optional[Dict[str, Any]] = None) -> str:
    if not out:
        if require:
            # "hosts {kind}" would be false here: the nodes host it, they
            # cannot serve the ask. Absence and a requirement must not look
            # alike.
            need = ", ".join(_render_clause(k, v) for k, v in require.items())
            return (f"no fresh, ready {kind} node satisfies {need} "
                    f"from {vantage}; {len(filtered)} candidate(s) filtered")
        return (f"no fresh, ready node hosts {kind} from {vantage}; "
                f"{len(filtered)} candidate(s) filtered")
    first = out[0]
    tail = ""
    if len(out) > 1:
        runner = out[1]
        tail = (f"; next was {runner.target_id} at band{runner.distance_band}"
                f" ({runner.reason})")
    return (f"{first.target_id} is the nearest fresh, ready {kind} from "
            f"{vantage} at band{first.distance_band}{tail}")


def is_stale(ranking: dict, now: Optional[float] = None) -> bool:
    """Past its TTL. A consumer must DISCARD rather than downgrade — a stale
    ranking is worse than none, because none falls back to a working default and
    stale looks authoritative."""
    now = time.time() if now is None else now
    return now - float(ranking.get("generated_at", 0)) > float(
        ranking.get("ttl_s", DEFAULT_TTL_S))
