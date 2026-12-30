"""Embed nodes on the mesh: where a `/v1/embeddings` need goes when no unit of
THIS node meets it.

The gateway's admission is for LOADING a model onto a card. A CPU/Vulkan embed
node (livestack_node.embedding; the fleet runs EmbeddingGemma 2 only) loads nothing the
planner arbitrates and serves from its own process, so there is nothing to
admit: the question is only "which live embed node declares what the caller
asked for?", and the broker's `/fleet` view already answers it. Callers state
the need (`require:class=embed,dim=512,multilingual=true`) and never learn a
node's address; before this a need no local unit met was a 503 even though a
node on the mesh met it.

`attrs_meet` is the one comparator for both this and `_local_satisfies`, so a
clause cannot mean one thing for a local unit and another for a fleet node.
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Callable, Iterable, Mapping, Optional

import httpx

from livestack_node.requirements import attrs_meet  # noqa: F401  (re-exported: the one comparator)
from livestack_node.announce import _scope_admits

def embed_nodes(fleets: Iterable[Mapping]) -> "list[dict]":
    """Live embed units across broker `/fleet` views: [{base, host, model, attrs,
    probe_ms, node}]. A node counts when it is `fresh`, serves kind `embed`,
    and reports `ready`; a unit with no attributes cannot meet any clause and
    is skipped."""
    out: "list[dict]" = []
    seen: set = set()
    for fleet in fleets:
        for host_id, host in (fleet.get("hosts") or {}).items():
            for n in host.get("nodes") or []:
                if n.get("state") != "fresh" or "embed" not in (n.get("kinds") or []) or not n.get("ready"):
                    continue
                peer = str(n.get("peer") or "")
                base = peer.rsplit("/livestack", 1)[0]
                if not base:
                    continue
                for u in n.get("units") or []:
                    attrs = u.get("attributes") or {}
                    if not attrs.get("model") or (base, attrs["model"]) in seen:
                        continue
                    seen.add((base, attrs["model"]))
                    out.append({"base": base, "host": host_id, "model": attrs["model"], "attrs": dict(attrs),
                                "probe_ms": n.get("probe_ms"), "node": u.get("kind") or base,
                                "resident": u.get("resident") is not False, "scope": n.get("scope")})
    return out


def _scope_allows(scope, owner: Optional[str]) -> bool:
    """A node row carrying a `scope` grant (`{"kind": ..., "id": ...}`) serves only
    callers whose resolved owner it admits. An anonymous caller (`owner=None`)
    never matches a scoped node."""
    if not isinstance(scope, dict) or not str(scope.get("id") or "").strip():
        return True
    if not owner:
        return False
    return _scope_admits(scope, owner)


def fetch_seed_nodes(seeds: Iterable[str], get: Callable = None, timeout: float = 2.0) -> "list[dict]":
    """Embed units of explicit seed nodes, read from the nodes themselves.

    Unlike `embed_nodes` (which reads broker `/fleet` rows and therefore only
    ever sees nodes that registered with a shared broker), seed nodes are named
    by the router itself (`HARMONY_EMBED_SEED_PEERS`). A private loopback node
    running with `LIVESTACK_REGISTER=0` never appears in any shared broker view,
    yet its local router can still serve it to its own callers -- and no other
    machine's router can. Unit `attributes` come from each node's own
    `/livestack/residence` and fitness from `/livestack/capability`, never from
    hardcoded assumptions; a seed that does not answer or reports not-ready is
    omitted so fleet candidates can take over.
    """
    get = get or httpx.get
    out: "list[dict]" = []
    seen: set = set()
    for raw in seeds:
        base = str(raw or "").strip().rstrip("/")
        if not base:
            continue
        try:
            cap_r = get(f"{base}/livestack/capability", timeout=timeout)
            if getattr(cap_r, "status_code", 200) != 200:
                continue
            cap = cap_r.json()
            if cap.get("ready") is False:
                continue
            res_r = get(f"{base}/livestack/residence", timeout=timeout)
            if getattr(res_r, "status_code", 200) != 200:
                continue
            res = res_r.json()
        except Exception:
            continue
        for u in res.get("units") or []:
            attrs = u.get("attributes") or {}
            if not attrs.get("model") or attrs.get("class", "embed") != "embed":
                continue
            if (base, attrs["model"]) in seen:
                continue
            seen.add((base, attrs["model"]))
            out.append({"base": base, "host": cap.get("host_id") or base, "model": attrs["model"],
                        "attrs": dict(attrs), "probe_ms": 0.0, "node": u.get("kind") or base,
                        "resident": u.get("resident") is not False,
                        "scope": cap.get("scope") or None, "seed": True})
    return out


_SEED_CACHE: dict = {}


def seed_embed_nodes(ttl: float = None) -> "list[dict]":
    """Cached `fetch_seed_nodes` for `HARMONY_EMBED_SEED_PEERS` (comma-separated base URLs).

    Empty list when unset: callers that configure no seeds are untouched."""
    raw = os.environ.get("HARMONY_EMBED_SEED_PEERS", "")
    bases = tuple(s.strip() for s in raw.split(",") if s.strip())
    if not bases:
        return []
    if ttl is None:
        ttl = float(os.environ.get("HARMONY_EMBED_SEED_TTL_S", "5"))
    now = time.monotonic()
    hit = _SEED_CACHE.get(bases)
    if hit and now - hit[0] < ttl:
        return list(hit[1])
    nodes = fetch_seed_nodes(bases)
    _SEED_CACHE[bases] = (now, nodes)
    return list(nodes)


class NetDistance:
    """How far each embed node is from THIS router, by its own calls.

    The view's `probe_ms` is the BROKER's distance. A router on another
    continent inherits the wrong order from it: from the Tokyo hub (2026-12-21)
    zz-whitby had probe_ms 16.5 and a 185 ms connect, xc-mac-studio 556 and
    37 ms. A query embed is ~0.3 s end to end, so that is half its time. Each
    call records its network time (round trip less the node's `x-compute-ms`)
    as an EWMA, and a node with no sample younger than `ttl` is measured by a
    `/health` ping off the request path, so a new or recovered node gets
    measured instead of ranked by a guess. Bounded: one entry per node
    measured within `ttl`."""

    def __init__(self, alpha: float = 0.3, ttl: float = 120.0, clock: Callable[[], float] = time.monotonic):
        self.alpha, self.ttl, self.clock = alpha, ttl, clock
        self.samples: "dict[str, tuple[float, float]]" = {}   # base -> (ewma_ms, at)

    def record(self, base: str, round_trip_ms: float, compute_ms) -> None:
        try:
            compute = float(compute_ms) if compute_ms is not None else 0.0
        except (TypeError, ValueError):
            compute = 0.0
        sample = max(0.0, round_trip_ms - compute)
        prev = self.samples.get(base)
        ewma = sample if prev is None else prev[0] + self.alpha * (sample - prev[0])
        self.samples[base] = (ewma, self.clock())

    def order(self, nodes: "list[dict]", *, bulk: bool = False) -> "list[dict]":
        """Resident before cold, measured before unmeasured. Within each
        warm group, large batches try shared CPUs last. Use distance for
        measured peers and broker order to break ties.
        Measuring a cold node costs a load (12 s seen), and
        exploring with a real request cost that request 1.5-6 s on 2026-12-21,
        so unmeasured nodes are measured by `unmeasured()` pings instead and
        serve only when no measured one answers."""
        now = self.clock()
        for base in [b for b, (_, at) in self.samples.items() if now - at > self.ttl]:
            del self.samples[base]

        def rank(node):
            sample = self.samples.get(node["base"])
            warm = node.get("resident", True)
            # Network time excludes compute. A nearby CPU took 10 s for 16
            # passages against a 3.9 s deadline. Keep it as a warm fallback
            # and preserve the caller's private seed and explicit selectors.
            defer_cpu = (bulk and warm and not node.get("seed")
                         and (node.get("attrs") or {}).get("backend") == "cpu")
            return not warm, sample is None, defer_cpu, sample[0] if sample else 0

        return sorted(nodes, key=rank)

    def unmeasured(self, nodes: "list[dict]") -> "list[str]":
        """Resident nodes with no live sample: what the caller should ping."""
        return [n["base"] for n in nodes if n.get("resident", True) and n["base"] not in self.samples]


class AmbiguousEmbedder(Exception):
    """The need is met by embedders of different MODELS and does not name one."""

    def __init__(self, models):
        self.models = sorted(models)
        super().__init__(
            f"{len(self.models)} embedding models meet this need ({', '.join(self.models)}); "
            "vectors from different models are not comparable, so name one with `model=<id>`")


def pick_all(requires: Mapping, nodes: Iterable[Mapping], owner: Optional[str] = None) -> "list[dict]":
    """Every node whose unit meets `requires` and admits `owner` (a node's `scope`
    grant), those holding it first (a cold one must load it, and may evict another
    model to), then nearest first (lowest broker probe; a node that never
    reported one sorts last, not first).

    An embedding space is a data contract: when the satisfying nodes serve
    different models, choosing among them by distance would hand one caller a
    different space on different days. That is `AmbiguousEmbedder`, not a pick.
    Several nodes serving the SAME model are interchangeable, so a caller may
    fall through the list when the nearest one is busy."""
    ok = [n for n in nodes if attrs_meet(n["attrs"], requires) and _scope_allows(n.get("scope"), owner)]
    models = {n["model"] for n in ok}
    if len(models) > 1:
        raise AmbiguousEmbedder(models)
    return sorted(ok, key=lambda n: (not n.get("resident", True), n.get("probe_ms") is None,
                                     n.get("probe_ms") or 0.0))


def pick(requires: Mapping, nodes: Iterable[Mapping], owner: Optional[str] = None) -> Optional[dict]:
    """The nearest node whose unit meets `requires` and admits `owner`, or None."""
    return next(iter(pick_all(requires, nodes, owner=owner)), None)


# One `/fleet` may take 3-15 s on a many-node mesh; see fleet_route.FLEET_FETCH_TIMEOUT_S.
FLEET_FETCH_TIMEOUT_S = float(os.environ.get("HARMONY_FLEET_FETCH_TIMEOUT_S", "20"))


def fetch_fleets(brokers: Iterable[str], get: Callable) -> "list[dict]":
    """`/fleet` of every broker that answers. All of them, not the first: the
    dispatch broker on the gateway's own host lists only that host's nodes,
    while the federated view lists the mesh."""
    out = []
    for base in brokers:
        try:
            out.append(get(f"{base}/fleet", timeout=FLEET_FETCH_TIMEOUT_S).json())
        except Exception:
            continue
    return out


class EmbedView:
    """The embed nodes the brokers currently list, shared by every request.

    Each request used to fetch `/fleet` itself with a 3 s timeout. A broker that
    answers in 3-4 s now and then (observed on node-a) dropped the
    node from that ONE request's view, which then fell through to local
    admission and answered `503 nothing satisfies` for a node that was fine --
    and a burst of N requests made the slow answer likelier, not less. So: one
    refresh at a time (single-flight), reused for `ttl` seconds, and when a
    refresh finds no embed node the last non-empty view is kept for `grace`
    seconds. A node that is really gone is dropped once the grace is over; its
    own dead-node 502 covers the gap."""

    def __init__(self, ttl: float = 5.0, grace: float = 60.0):
        self.ttl, self.grace = ttl, grace
        self.nodes: "list[dict]" = []
        self.fetched = 0.0           # when `nodes` was last refreshed
        self.last_good = 0.0         # when `nodes` was last non-empty
        self._lock: "asyncio.Lock | None" = None

    async def get(self, fetch: Callable[[], "list[dict]"]) -> "list[dict]":
        if self._lock is None:
            self._lock = asyncio.Lock()
        if time.monotonic() - self.fetched < self.ttl:
            return self.nodes
        async with self._lock:
            now = time.monotonic()
            if now - self.fetched < self.ttl:      # another request refreshed while we waited
                return self.nodes
            fresh = embed_nodes(await asyncio.get_running_loop().run_in_executor(None, fetch))
            if fresh:
                self.nodes, self.last_good = fresh, time.monotonic()
            elif time.monotonic() - self.last_good >= self.grace:
                self.nodes = []
            self.fetched = time.monotonic()
            return self.nodes
