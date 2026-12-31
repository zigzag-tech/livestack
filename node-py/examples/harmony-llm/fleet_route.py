"""Fleet routing for a request that states how fast it needs an answer.

A node's own path (resident unit here, a same-host peer that holds it, the host
broker's admission) never looks past this host: the fleet broker plans and
records, and the chat path did not ask it. So a caller that said
`harmony_prefer: [{"metric": "llm.decode_tok_s", "direction": "max"}]` got the
fastest unit ON THE HOST IT HAPPENED TO DIAL, which is a preference about the
caller's address book, not about speed.

This module answers the fleet question with the fleet's own ranking
(`livestack_node.fleet_rank.rank`) over the fleet broker's read-only view:
requirement first (what can serve it at all), warm before cold, then the
caller's preference over each node's MEASURED per-unit evidence (published by
`server._fleet_inventory`), then distance and load. The winner is a node URL;
the caller of `choose` forwards there with `ROUTED_HEADER` set so the receiving
node serves locally instead of asking again.

A request routes across hosts when it states a SPEED preference, or when nothing
resident, unsaturated and in-policy on this node can serve it (`trigger` on the
route record): travelling then costs one hop, and staying costs a model load.

What a route is: a VIEW (the fleet broker's `/fleet`, cached, bounded stale) plus
a target that VALIDATES. `x-harmony-routed` carries the router's id, what it
expects (`expect=warm|cold`) and the contract version (`v=`). A warm-routed
request is served resident-only by the target or refused `409 route_stale`
before any byte; the router retries once (`send_routed`) and never after a
body byte has reached its caller. See openspec change harmony-regional-llm-routing.
"""
from __future__ import annotations

import asyncio
import copy
import gc
import json
import os
import re
import sys
import threading
import time
from typing import Callable, NamedTuple, Optional

import httpx

from livestack_node import placement
from livestack_node.fleet_rank import fast_but_unavailable, slow_answer_s
from livestack_node.placement_default import problem_from_fleet

class CallerGone(Exception):
    """The transport reported that the request no longer has a reader."""


async def while_connected(request, operation, discard):
    """Wait only after consuming the request body and before streaming.

    Uvicorn reports disconnect via receive. It need not cancel the request
    task. Give the operation exclusive ownership of any result until it is
    returned here, including a slot granted while checking the connection.
    """
    check = getattr(request, "is_disconnected", None)
    if check is None:
        return await operation
    task = asyncio.ensure_future(operation)
    try:
        while not task.done():
            done, _ = await asyncio.wait({task}, timeout=0.25)
            if not done and await check():
                raise CallerGone()
    except BaseException:
        task.cancel()
        # A completed task ignores cancel(). Join before releasing any
        # resource it won at the same instant the caller left.
        await asyncio.gather(task, return_exceptions=True)
        if not task.cancelled() and task.exception() is None:
            await discard(task.result())
        raise
    return task.result()


async def discard_response(response):
    await response.aclose()


async def post_embedding(request, client, url, **options):
    """Both gateways buffer the full embedding response before sending it.

    The caller can leave during discovery, during a busy delay, while the
    process node awaits admission or even as the HTTP response arrives.
    Only the request socket belongs to this call. The route client's other
    connections must remain available to live callers.
    """
    gone = getattr(request, "is_disconnected", None)
    if gone and await gone():
        raise CallerGone()
    response = await while_connected(request, client.post(url, **options), discard_response)
    if gone and await gone():
        await response.aclose()
        raise CallerGone()
    return response


async def discard_routed(result):
    # The router owns the shared client. Close just this HTTP stream.
    await result[0].aclose()


# Kinds whose units declare a `class` attribute, so "class=<kind>" is a real
# default requirement. Anything else (speech: polyasr, polytts) ranks on kind alone.
CLASS_KINDS = frozenset({"llm", "embed"})
SPEED_METRICS = frozenset({"llm.decode_tok_s", "llm.first_token_ms"})
# Set on a request this routing already placed. The receiver must not route it
# again: two nodes with different views could otherwise bounce it.
ROUTED_HEADER = "x-harmony-routed"
# Version of the routed-request contract (the header's grammar and the
# `route_stale` refusal). A target that does not support the version a router
# sends answers 409 `route_contract` naming both, rather than misbehaving.
ROUTE_CONTRACT = 1
# The newest contract this build understands (a target's answer to `v=`).
SUPPORTED_CONTRACT = ROUTE_CONTRACT
_VIEW_TTL_S = 10.0
# How long one `GET /fleet` may take. The federated view of a many-node mesh
# answers in 3-15 s (observed 2026-11-14: the tower's fleetd, cold) -- a 3 s cap
# read that as "no fleet view" and refused requests a node could serve.
FLEET_FETCH_TIMEOUT_S = float(os.environ.get("HARMONY_FLEET_FETCH_TIMEOUT_S", "20"))
# How long the last good view may stand in when the fleet broker cannot be
# reached. Past it the node serves locally / same-host only: a view that old
# looks authoritative and is not.
STALE_MAX_S = float(os.environ.get("HARMONY_LLM_VIEW_STALE_MAX_S", "300"))
# The answer length assumed when a request sets no `max_tokens`: a typical
# chat reply. It only prices a cold host against a warm one (fleet_rank's
# finish-time rule); the request itself is forwarded unchanged.
DEFAULT_EXPECTED_TOKENS = 512

BUSY_MARK_TTL_S = float(os.environ.get("HARMONY_FLEET_BUSY_MARK_TTL_S", "20"))

_lock = threading.Lock()
_cache: "dict[str, tuple[float, dict]]" = {}
_busy_marks: "dict[tuple[str, str], float]" = {}
_refreshed: "dict[str, int]" = {}  # lifetimes can overlap while the old fetch unwinds


_output_lock = threading.Lock()


def log_line(text: str) -> None:
    # The fleet refresher and request loop share stdout. Keep the terminator
    # with its record even when the writer yields, independent of the view lock.
    with _output_lock:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()


class Routed(NamedTuple):
    router_id: str
    expect: str          # "warm" | "cold"
    version: int


def format_routed(router_id: str, expect: str, version: int = ROUTE_CONTRACT) -> str:
    return f"{router_id};expect={expect};v={version}"


def parse_routed(value: "str | None") -> "Routed | None":
    """`<router-id>;expect=warm|cold;v=<n>`. A bare id (the pre-contract form)
    is a cold route at version 1: a missing `expect` means cold, today's
    behaviour. None when the header is absent."""
    if not value or not value.strip():
        return None
    parts = [p.strip() for p in value.split(";")]
    fields = dict(p.split("=", 1) for p in parts[1:] if "=" in p)
    expect = fields.get("expect", "cold")
    try:
        version = int(fields.get("v", 1))
    except ValueError:
        version = -1
    return Routed(parts[0], expect if expect in ("warm", "cold") else "cold", version)


def new_request_id() -> str:
    import uuid
    return uuid.uuid4().hex


def wants_fleet_route(prefer, headers, *, no_warm_local: bool = False,
                      saturated: bool = False, slow: bool = False) -> "str | None":
    """Why this request should be ranked over the fleet, or None to serve as
    before: a speed clause in `prefer` ("speed"), a local unit that is resident
    but full ("saturated"), one whose measured speed collapsed ("slow"), or no resident, unsaturated, in-policy local unit can
    serve it ("no_warm_local"). Never for a request that was already routed --
    two nodes with different views could bounce it."""
    if headers.get(ROUTED_HEADER):
        return None
    if any(isinstance(c, dict) and c.get("metric") in SPEED_METRICS
           for c in (prefer or [])):
        return "speed"
    if saturated:
        return "saturated"
    if slow:
        return "slow"
    return "no_warm_local" if no_warm_local else None


def _apply_busy_marks(url: str, view: dict) -> dict:
    """Return `view` with unexpired busy overlays applied to a copy (caller holds _lock)."""
    now = time.time()
    for key, exp in list(_busy_marks.items()):
        if exp <= now:
            _busy_marks.pop(key, None)
    if len(_busy_marks) > 512:
        for key in sorted(_busy_marks, key=_busy_marks.get)[:len(_busy_marks) - 512]:
            _busy_marks.pop(key, None)
    marked = {target for (u, target), exp in _busy_marks.items() if u == url and exp > now}
    if not marked:
        return view
    out = copy.deepcopy(view)
    for host in (out.get("hosts") or {}).values():
        for node in host.get("nodes") or []:
            peer = str(node.get("peer") or "")
            base = (peer[: -len("/livestack")] if peer.endswith("/livestack") else peer).rstrip("/")
            if base in marked:
                node["ready"] = False
                for u in node.get("units") or []:
                    if isinstance(u, dict):
                        u["resident"] = False
    return out


def fleet_view(url: str, timeout: float = FLEET_FETCH_TIMEOUT_S, stale_max_s: "float | None" = None) -> "dict | None":
    """`GET <fleet broker>/fleet`, cached briefly. On a failed refresh the last
    good view stands in for up to `stale_max_s` (default STALE_MAX_S); past that
    None -- the caller keeps its local behaviour (a missing view is not a
    verdict)."""
    now = time.time()
    stale_max = STALE_MAX_S if stale_max_s is None else stale_max_s
    with _lock:
        hit = _cache.get(url)
        if hit and now - hit[0] < _VIEW_TTL_S:
            return _apply_busy_marks(url, hit[1])
        refreshed = url in _refreshed
    if refreshed:
        # A background refresher owns this URL: the request path NEVER fetches.
        # A synchronous GET here runs on the router's event loop and stalls
        # every session on it -- 2026-11-17 14:05 CST, a China dictation waited
        # 6 s between WS accept and engine choice while the node-e router
        # fetched Vaughan's /fleet (2-9 s), and the client's 6 s handshake
        # timeout fired. Serve the last good view, bounded by stale_max.
        if hit and now - hit[0] <= stale_max:
            with _lock:
                current = _cache.get(url)
                if current and time.time() - current[0] <= stale_max:
                    return _apply_busy_marks(url, current[1])
        return None
    try:
        view = httpx.get(f"{url.rstrip('/')}/fleet", timeout=timeout).json()
        if not isinstance(view, dict) or not isinstance(view.get("hosts"), dict):
            raise ValueError("not a fleet view")
    except Exception:
        if hit and now - hit[0] <= stale_max:
            with _lock:
                current = _cache.get(url)
                if current and time.time() - current[0] <= stale_max:
                    return _apply_busy_marks(url, current[1])
        return None
    with _lock:
        _cache[url] = (now, view)
        _note_seen(url, view, now)
        return _apply_busy_marks(url, view)


# Every node row a view has shown, by fleet URL and peer, with when it was last
# seen: a node missing from the live view (restarting, re-announcing) is still
# DECLARED for this long, so a need only it meets is waited for, not refused
# (zz-whitby 2026-12-02: the critic's family!=inkling got "nothing satisfies"
# twice while flash_next's node restarted).
REMEMBER_S = 900.0
_seen: "dict[str, dict[str, dict]]" = {}


def _note_seen(url: str, view: dict, now: float) -> None:
    """Remember each node row, and each UNIT it shows, by when it was last seen.
    A unit's absence never erases it: a node restarting stays in the view with
    no units, and overwriting the row then forgot flash_next exactly when it was
    needed (zz-whitby 2026-12-02, 12 "nothing satisfies" in 30 min)."""
    rows = _seen.setdefault(url, {})
    for hid, host in (view.get("hosts") or {}).items():
        for n in (host or {}).get("nodes") or []:
            peer = str((n or {}).get("peer") or "")
            if not peer:
                continue
            prev = rows.get(peer) or {}
            units = dict(prev.get("units") or {})
            for u in (n or {}).get("units") or []:
                if isinstance(u, dict) and u.get("kind"):
                    units[u["kind"]] = (now, u)
            rows[peer] = {"at": now, "hid": hid, "node": n, "units": units}


# How long a unit the fleet once declared is still named when it is gone: a need only it
# meets is then refused as an OUTAGE ("unreachable since T"), not as a bad requirement.
# xc-tower-ubuntu 2026-12-03: tailscaled was stopped for 20 minutes, flash_next fell out of
# the 900 s memory, and histo's critic got "nothing satisfies" for a valid requirement.
OUTAGE_REMEMBER_S = 7 * 86400.0


def absent_since(view: "dict | None", url: str, target: str,
                 now: "float | None" = None) -> "dict | None":
    """For `target` (a peer URL chosen from a remembered view): its host, the units the fleet
    declared for it that the live `view` does not show, and when they were last seen. None
    when the live view shows everything remembered for it."""
    now = time.time() if now is None else now
    live: "dict[str, set]" = {}
    for host in ((view or {}).get("hosts") or {}).values():
        for n in (host or {}).get("nodes") or []:
            live[str((n or {}).get("peer") or "")] = {
                u.get("kind") for u in (n or {}).get("units") or [] if isinstance(u, dict)}
    with _lock:
        rows = dict(_seen.get(url) or {})
    for peer, row in rows.items():
        if not (_same(peer, target) or peer.startswith(target.rstrip("/"))
                or target.startswith(peer.rstrip("/"))):
            continue
        gone = {k: at for k, (at, _u) in (row.get("units") or {}).items()
                if k not in live.get(peer, set())}
        if not gone:
            return None
        last = max(gone.values())
        return {"host": row.get("hid"), "peer": peer, "units": sorted(gone),
                "last_seen": last, "absent_s": round(now - last, 1)}
    return None


def with_recent(view: "dict | None", url: str, max_age_s: float = REMEMBER_S,
                now: "float | None" = None) -> "dict":
    """The view plus what the fleet DECLARED within `max_age_s` and does not show
    now, as not ready and holding nothing: a node missing from the view, and a
    unit missing from a node that is still in it. Routing against it answers
    "could anything ever meet this need?". No view at all is an empty one."""
    if not isinstance(view, dict) or not isinstance(view.get("hosts"), dict):
        view = {"hosts": {}}
    now = time.time() if now is None else now
    hosts = {hid: {**(host or {}), "nodes": [dict(n) for n in (host or {}).get("nodes") or []]}
             for hid, host in view["hosts"].items()}
    live = {str(n.get("peer") or ""): n for host in hosts.values() for n in host["nodes"]}
    with _lock:
        rows = dict(_seen.get(url) or {})
    for peer, row in rows.items():
        recent = [{**u, "resident": False} for (at, u) in (row.get("units") or {}).values()
                  if now - at <= max_age_s]
        if not recent:
            continue
        if peer in live:
            n = live[peer]
            have = {u.get("kind") for u in n.get("units") or [] if isinstance(u, dict)}
            missing = [u for u in recent if u.get("kind") not in have]
            if missing:
                n["units"] = list(n.get("units") or []) + missing
        else:
            hosts.setdefault(row.get("hid") or "", {"nodes": []})["nodes"].append(
                {**(row.get("node") or {}), "ready": False, "remembered": True,
                 "detail": "remembered: not in the live view", "units": recent})
    return {**view, "hosts": hosts}


# Each fetch still leaves a few reference cycles, and the collector of Python 3.14.0-3.14.4
# falls behind on them: replaying real fleet views, a router grew from 68 to 146 MB over
# 25,000 fetches and was still rising; collecting every 20 fetches held it at 61 MB
# (zz-overlord, 2026-12-31).
COLLECT_EVERY_S = 60.0


def start_refresher(url: str, every_s: float = 5.0, timeout_s: float = FLEET_FETCH_TIMEOUT_S, *, on_first_view=None):
    """Keep the cached view for `url` fresh from a background thread, so a request
    never waits on the fleet broker. A router far from its broker (node-e ->
    the tower's fleetd: 1-6 s over the mesh) otherwise blocks its event loop on
    `fleet_view`'s synchronous GET every `_VIEW_TTL_S`, stalling every relayed
    audio stream. A failed refresh keeps the last good view (bounded by
    STALE_MAX_S, exactly as `fleet_view` does)."""
    stop = threading.Event()
    # One client for the life of the loop. `httpx.get` builds a client, and loads the whole
    # CA store, on every call; the discarded ones are reference cycles holding memory the
    # garbage collector does not count. Python 3.14.0-3.14.4 let them pile up: a router held
    # 1.1 GB (2026-12-30). No keep-alive: the broker drops an idle connection at about
    # `every_s`, and reusing one it has just closed would fail the refresh.
    client = httpx.Client(timeout=timeout_s, limits=httpx.Limits(max_keepalive_connections=0))
    with _lock:
        _refreshed[url] = _refreshed.get(url, 0) + 1

    def loop():
        notify = on_first_view
        collect_at = time.monotonic() + COLLECT_EVERY_S
        while not stop.is_set():
            began = time.monotonic()
            try:
                response = client.get(f"{url.rstrip('/')}/fleet")
                response.raise_for_status()
                view = response.json()
                if not isinstance(view, dict) or not isinstance(view.get("hosts"), dict):
                    raise ValueError("not a fleet view")
                if stop.is_set():
                    break
                with _lock:
                    now = time.time()
                    _note_seen(url, view, now)
                    _cache[url] = (now, view)
            except Exception as exc:
                # A malformed row or a broken connection must not kill refresh.
                log_line(json.dumps({"event": "fleet_refresh_failed", "url": url,
                                     "error": type(exc).__name__,
                                     "detail": str(exc)[:120]}))
            else:
                if notify is not None:
                    notify()
                    notify = None
            if time.monotonic() >= collect_at:
                gc.collect()
                collect_at = time.monotonic() + COLLECT_EVERY_S
            stop.wait(max(0.0, every_s - (time.monotonic() - began)))

        client.close()
        with _lock:
            if _refreshed[url] == 1:
                del _refreshed[url]
            else:
                _refreshed[url] -= 1

    t = threading.Thread(target=loop, name="fleet-view-refresher", daemon=True)
    t.start()
    return stop


def view_age_s(url: str) -> "float | None":
    """Seconds since the cached view for `url` was fetched."""
    with _lock:
        hit = _cache.get(url)
    return None if hit is None else round(time.time() - hit[0], 1)


def host_of(view: "dict | None", target_id: str) -> "str | None":
    """The fleet host id whose node answers at `target_id`, per this view."""
    for host_id, host in ((view or {}).get("hosts") or {}).items():
        for n in host.get("nodes") or []:
            if _same(str(n.get("peer") or "").rsplit("/livestack", 1)[0], target_id):
                return host_id
    return None


def served_by(own: str, forwarded: bool, upstream: "str | None", attempts: list,
              view: "dict | None") -> "str | None":
    """The host whose engine produced an answer, or None when this node cannot know.

    A relaying node repeats what the serving node said. A serving node too old to
    say is named from the view only if it was routed WARM: a warm target answers
    from its own resident unit, while a cold one may itself have relayed."""
    if not forwarded:
        return own
    if upstream:
        return upstream
    last = attempts[-1] if attempts else {}
    if last.get("expect") == "warm" and last.get("result") == "ok":
        return host_of(view, last["target"])
    return None


def mark_cold(url: str, target_id: str) -> None:
    """A target said it holds nothing resident: drop it from the cached view as
    a warm candidate until the next refresh, so the next request does not go
    straight back to it."""
    with _lock:
        hit = _cache.get(url)
        if not hit:
            return
        view = copy.deepcopy(hit[1])
        for host in (view.get("hosts") or {}).values():
            for node in host.get("nodes") or []:
                peer = str(node.get("peer") or "")
                if (peer[: -len("/livestack")] if peer.endswith("/livestack") else peer) == target_id:
                    node["ready"] = False
                    for u in node.get("units") or []:
                        if isinstance(u, dict):
                            u["resident"] = False
        _cache[url] = (hit[0], view)


def mark_busy(url: str, target_id: str) -> None:
    """Overlay a busy target for `HARMONY_FLEET_BUSY_MARK_TTL_S` (default 20 s) without
    mutating the cached view or its timestamp, so a stale broker view cannot pin it
    busy for `STALE_MAX_S` when refreshes fail."""
    now = time.time()
    ttl = max(0.1, float(BUSY_MARK_TTL_S))
    with _lock:
        for key, exp in list(_busy_marks.items()):
            if exp <= now:
                _busy_marks.pop(key, None)
        _busy_marks[(url, target_id.rstrip("/"))] = now + ttl
        if len(_busy_marks) > 512:
            for key in sorted(_busy_marks, key=_busy_marks.get)[:len(_busy_marks) - 512]:
                _busy_marks.pop(key, None)


def busy_advice(status: int, headers, raw: bytes) -> "tuple[bool, str, float | None]":
    """(is_busy, reason, retry_after_s) for a refusal a speech node sent.

    Only a 503 qualifies. `is_busy` when the body says `device_busy`, a
    `Retry-After` is present, or the facade's refusal text ("did not grant this
    device") says the planner declined; a bare 503 is still `(False, ..)` and is
    retried as an outage, not a busy window. `retry_after_s` is clamped to 1..300
    so a hostile node cannot park a route."""
    if status != 503:
        return False, "", None
    status_word, detail = "", ""
    try:
        doc = json.loads(raw or b"{}")
        if isinstance(doc, dict):
            status_word = str(doc.get("status") or "")
            detail = str(doc.get("detail") or "")
    except Exception:
        pass
    ra = headers.get("retry-after") if headers is not None else None
    try:
        retry_after = max(1.0, min(300.0, float(str(ra).strip()))) if ra is not None else None
    except ValueError:
        retry_after = 30.0
    busy = (status_word == "device_busy" or ra is not None
            or "did not grant this device" in detail)
    return busy, (detail or status_word or "device busy")[:200], retry_after


def node_vantage() -> str:
    """The caller's position as the ranker names it: `host:<LIVESTACK_HOST_ID>`
    when this machine's host id is declared, else `region:<LIVESTACK_NODE_REGION>`,
    else the broker's own ("direct"). Vantage is measurement origin, never a region
    eligibility filter."""
    host_id = (os.environ.get("LIVESTACK_HOST_ID") or os.environ.get("HARMONY_HOST_ID")
               or os.environ.get("LIVESTACK_MACHINE_ID") or "").strip()
    if host_id:
        return f"host:{host_id}"
    region = os.environ.get("LIVESTACK_NODE_REGION", "").strip().lower()
    return f"region:{region}" if region else "direct"


def effective_vantage(view: dict, vantage: "str | None" = None) -> str:
    """Resolve `host:<id>` vantage against fleet view: a pure router host absent from
    `hosts` (or with neither links nor region rows) cannot measure its own links, so
    fall back to `region:<LIVESTACK_NODE_REGION>` median rather than `unknown` bands.
    Measurement origin only — never sets region policy."""
    v = vantage or node_vantage()
    if not v.startswith("host:"):
        return v
    hid = v.split(":", 1)[1]
    row = (view.get("hosts") or {}).get(hid)
    has_links = bool(row and row.get("links"))
    has_region = bool(row and any((n or {}).get("region") for n in (row.get("nodes") or [])))
    if has_links or has_region:
        return v
    region = os.environ.get("LIVESTACK_NODE_REGION", "").strip().lower()
    return f"region:{region}" if region else v


def choose(view: dict, require: "dict | None", prefer: list, self_base: str,
           now: "float | None" = None,
           expected_tokens: "int | None" = None,
           vantage: "str | None" = None,
           regions: "list[str] | None" = None,
           exclude: "tuple | list" = (),
           kind: str = "llm", max_wait_s: "float | None" = None,
           single_classifier: bool = False, bounded_generation: bool = False) -> "tuple[Optional[str], dict]":
    """(base URL to forward to, or None to serve here; the routing record).

    The record is the explanation: who won, every ranked target with its
    reason and preference receipt, and every filtered one with the rule that
    removed it. It goes on the demand record and is what `/harmony/route`
    returns for a dry run. `expect` says whether the chosen target was warm in
    the ranking (the receiver then serves resident-only) or cold (it may load).
    `exclude` drops targets a first attempt already failed against."""
    tokens = expected_tokens or DEFAULT_EXPECTED_TOKENS
    vantage = effective_vantage(view, vantage)
    # `class` is an LLM/embed unit attribute. A speech node's units (`asr`,
    # `align`) declare none, so defaulting the clause there would filter every
    # speech node as "no unit satisfies class=polyasr".
    require = require or ({"class": kind} if kind in CLASS_KINDS else None)
    # Eligibility (hard) is stamped by the problem builder; ordering (soft) is the
    # configured ranker's, falling back to default-v1 (livestack_node.placement).
    problem, result = problem_from_fleet(view, kind, vantage=vantage, require=require,
                                         prefer=prefer, regions=regions, expected_tokens=tokens,
                                         exclude=exclude, now=now, max_wait_s=max_wait_s,
                                         single_classifier=single_classifier, bounded_generation=bounded_generation)
    decision = placement.run(problem)
    by_id = {t["target_id"]: t for t in result.get("targets") or []}
    targets = [{**by_id[r["id"]], "rank": i + 1} if r["id"] in by_id else {"target_id": r["id"], "rank": i + 1}
               for i, r in enumerate(decision["ranking"])]
    chosen = decision["chosen"]
    top = targets[0] if targets else {}
    record = {
        "chosen": chosen,
        "self": self_base,
        "decision": ("no fleet target" if not chosen
                     else "serve here" if _same(chosen, self_base) else "forward"),
        "reason": result.get("reason"),
        "vantage": vantage,
        "regions": list(regions or []),
        "expect": ("cold" if str(top.get("reason") or "").startswith("cold") else "warm")
                  if chosen else None,
        "contract_version": ROUTE_CONTRACT,
        "expected_tokens": tokens,
        **({"single_classifier": True} if single_classifier is True else {}),
        **({"bounded_generation": True} if bounded_generation is True else {}),
        **({"max_wait_s": max_wait_s} if max_wait_s is not None else {}),
        "view_generated_at": view.get("generated_at"),
        "targets": [{**{k: t.get(k) for k in ("target_id", "host_id", "rank", "reason",
                                               "preferences", "finish_s")},
                     **{k: t[k] for k in ("estimated_wait_s", "estimated_service_s",
                                          "slot_available", "classifier_samples",
                                          "classifier_overlap_s", "generation_samples") if k in t}} for t in targets],
        "filtered": [{"target_id": c.target_id, "host_id": c.host_id, "reason": c.reason}
                     for c in result.get("candidates") or []
                     if getattr(c, "outcome", "") == "filtered"
                     and not c.reason.startswith("filtered: does not host")],
        "placement": {"problem_id": decision["problem_id"], "ranker": decision["ranker"],
                      "fallback": decision["fallback"], "shadow": decision["shadow"],
                      "attempt_policy": decision["attempt_policy"]},
    }
    # The best there is right now has collapsed: say so, and name what is fast but
    # cannot take the request at this moment, so the caller can decide to wait.
    at = time.time() if now is None else now
    slow_s = slow_answer_s(top.get("inventory"), tokens, at) if kind == "llm" else None
    if slow_s:
        record["slow_answer_s"] = slow_s
        record["fast_but_unavailable"] = fast_but_unavailable(result, at)
    if not chosen or _same(chosen, self_base):
        return None, record
    return chosen, record


class RouteFailed(Exception):
    """Both attempts (or the only one) were refused; `status` is what the caller
    gets and `attempts` is everything that was tried."""

    def __init__(self, status: int, attempts: list, retry_after_s: "float | None" = None):
        self.status, self.attempts, self.retry_after_s = status, attempts, retry_after_s
        super().__init__(json.dumps({"error": "route_failed", "attempts": attempts}))


# A queue that refuses at once has cost the caller nothing. One that refuses after this
# long spent the caller's wait, and its answer is final.
PROMPT_REFUSAL_S = 2.0


def spare_target(record: dict, tried: "list | tuple") -> "str | None":
    """The best-ranked target not yet tried that is LOADED and shows a free slot."""
    return next((t["target_id"] for t in record.get("targets") or []
                 if t.get("slot_available") and t["target_id"] not in tried
                 and not str(t.get("reason") or "").startswith("cold")), None)


async def send_routed(*, first: "tuple[str, str]", rechoose: "Callable[[list], tuple[Optional[str], str]]",
                      router_id: str, request_id: str, method: str, path: str, body: bytes,
                      headers: dict, params: dict, timeout, attempts: list,
                      on_stale: "Callable[[str], None] | None" = None,
                      max_attempts: int = 2, retry_unavailable: bool = False,
                      on_busy: "Callable[[str], None] | None" = None,
                      spare: "Callable[[list], Optional[str]] | None" = None,
                      client: "httpx.AsyncClient | None" = None,
                      url_prefix: str = "/v1", wait_until: "float | None" = None):
    """Forward to `first = (target base, expect)`. A stale route or a connection
    failure before the response can ask `rechoose(excluded targets)` once.
    A prompt queue refusal (429) is tried once more on `spare(tried)`, a loaded target
    with a free slot; without one, or after a wait, it is final and never loads a model.
    Returns `(response, client)` of the attempt that answered,
    still unread, for the caller to stream. Raises RouteFailed with every attempt
    when nothing answered. A refusal is only ever acted on BEFORE the first body
    byte reaches the caller (nothing here streams), so a retry cannot replay a
    half-delivered answer.

    `max_attempts` bounds the tries (default 2). A pre-byte `503` from a
    COLD-routed attempt (the target's admission declined to load) is always a
    refusal to fail over from; a warm target's 503 is its answer.
    `retry_unavailable` (speech) also treats a warm pre-byte `503` that way: `busy: <reason>`
    when it carries busy advice (`busy_advice`), `unavailable` otherwise. A busy
    target is dropped from the cached view via `on_busy`. `RouteFailed.retry_after_s`
    is the shortest advertised busy window, for the caller's `Retry-After`.

    `attempts` is appended in place: `{target, expect, result}` per try.

    `client`: a long-lived pooled client to send on (the router's, so a warm
    keep-alive connection is reused instead of paying a TCP handshake and slow
    start per request on a relayed link). It is never closed here, and the one
    returned is that same client: the caller closes only a client it did not
    pass. Without one, each attempt gets its own client, closed on refusal and
    handed back with the answer for the caller to close."""
    # A positive explicit LLM wait belongs to the dispatch, not the receiver.
    # Both entry points preserve attempts across re-picks. Leave the first
    # body byte-exact and never apply this deadline to an accepted response.
    def expired():
        return wait_until is not None and time.monotonic() >= wait_until

    def next_body():
        if wait_until is None or not attempts:
            return body
        remaining = wait_until - time.monotonic()
        if remaining <= 0:
            return None
        request = json.loads(body)
        request["harmony_max_wait_s"] = min(remaining, request["harmony_max_wait_s"])
        return json.dumps(request, separators=(",", ":")).encode()

    owned = client is None
    base_path = url_prefix.rstrip("/")
    rel_path = f"{base_path}/{path}" if path else base_path
    tried: list = []
    retry_after_s: "float | None" = None
    target, expect = first
    full = None         # the first queue refusal, the answer if the spare does no better
    status = 503
    for attempt in range(max_attempts):
        payload = next_body()
        if payload is None:
            if full is not None:
                return full, client
            break
        tried.append(target)
        asked_at = time.monotonic()
        hdrs = {**headers, ROUTED_HEADER: format_routed(router_id, expect),
                "x-request-id": request_id}
        if owned:
            client = httpx.AsyncClient(timeout=timeout)
        refused, status = None, 502
        try:
            req = client.build_request(method, f"{target}{rel_path}", content=payload,
                                       headers=hdrs, params=params, timeout=timeout)
            resp = await client.send(req, stream=True)
            # Do not turn a caller deadline into a retry, nor a full queue into a new
            # model load on another host: only a prompt refusal, once, to a free slot.
            if (resp.status_code == 429 and spare and full is None and attempt < max_attempts - 1
                    and not expired() and time.monotonic() - asked_at < PROMPT_REFUSAL_S):
                other = spare(list(tried))
                if other:
                    full = _Replay(429, resp.headers, await resp.aread())
                    await resp.aclose()
                    if owned:
                        await client.aclose()
                    attempts.append({"target": target, "expect": expect, "result": "429"})
                    target, expect = other, "warm"
                    continue
            if resp.status_code == 409:
                raw = await resp.aread()
                try:
                    err = json.loads(raw)
                except Exception:
                    err = {}
                if err.get("error") == "route_stale":
                    refused, status = f"route_stale/{err.get('reason')}", 503
                    if err.get("reason") == "not_resident" and on_stale:
                        on_stale(target)
                else:
                    # Some other 409 (a contract mismatch) is the target's final
                    # answer, not a stale view: hand it back untouched.
                    attempts.append({"target": target, "expect": expect, "result": "409"})
                    return _Replay(resp.status_code, resp.headers, raw), client
            # A COLD-routed 503 is the target's admission refusing to load (no
            # byte sent, nothing loaded): the next cold target may load and
            # serve. Handing it to the caller 503'd every chat completion for
            # two minutes on 2026-11-21 while node-g's planner refused and
            # node-h, ranked second, could have loaded in ~28 s.
            elif (retry_unavailable or expect == "cold") and resp.status_code == 503:
                raw = await resp.aread()
                busy, why, ra = busy_advice(503, resp.headers, raw)
                refused, status = (f"busy: {why}" if busy else f"unavailable: {why}"), 503
                if busy and on_busy:
                    on_busy(target)
                if ra is not None:
                    retry_after_s = ra if retry_after_s is None else min(retry_after_s, ra)
            if refused is None:
                attempts.append({"target": target, "expect": expect,
                                 "result": "ok" if resp.status_code < 400 else str(resp.status_code)})
                return resp, client
            await resp.aclose()
        except Exception as e:
            refused, status = f"{type(e).__name__}: {e or '(no message)'}", 502
        if owned:
            await client.aclose()
        attempts.append({"target": target, "expect": expect, "result": refused})
        if full is not None:
            return full, client
        if attempt == max_attempts - 1 or expired():
            break
        nxt, nxt_expect = rechoose(list(tried))
        if not nxt and expect == "warm" and refused == "route_stale/not_resident":
            # The target ANSWERED: it is up and holds nothing resident (it just
            # restarted, or idled out), and nothing else can serve. Send it the same
            # request cold, so its own admission may load the unit, rather than
            # fail a need it can meet (zz-whitby 2026-12-02: route_failed 503 in 3 s
            # while flash_next's node restarted).
            nxt, nxt_expect = target, "cold"
        if not nxt:
            break
        target, expect = nxt, nxt_expect
    # EVERY target refused only because it was BUSY (`saturated`, or a 429): the
    # request is fine and the fleet is merely full. A warm-routed request is
    # resident-only and never queues, so a burst would turn into 503s where the
    # node's own path used to queue it (FIFO, bounded, 429 past the bound). Hand
    # it, cold-marked, to the first target: that is today's behaviour exactly
    # (the target may queue), and it is the only attempt that waits.
    if attempts and all(a["result"].endswith("saturated") or a["result"].startswith("saturated")
                        for a in attempts):
        payload = next_body()
        if payload is None:
            raise RouteFailed(status, attempts, retry_after_s)
        first_target = attempts[0]["target"]
        hdrs = {**headers, ROUTED_HEADER: format_routed(router_id, "cold"),
                "x-request-id": request_id}
        if owned:
            client = httpx.AsyncClient(timeout=timeout)
        try:
            req = client.build_request(method, f"{first_target}{rel_path}", content=payload,
                                       headers=hdrs, params=params, timeout=timeout)
            resp = await client.send(req, stream=True)
            attempts.append({"target": first_target, "expect": "cold",
                             "result": "ok" if resp.status_code < 400 else str(resp.status_code)})
            return resp, client
        except Exception as e:
            if owned:
                await client.aclose()
            attempts.append({"target": first_target, "expect": "cold",
                             "result": f"{type(e).__name__}: {e or '(no message)'}"})
            status = 502
    raise RouteFailed(status, attempts, retry_after_s)


class _Replay:
    """A read response replayed to a streaming caller (`aiter_raw`/`aclose`)."""

    def __init__(self, status_code, headers, raw):
        self.status_code, self.headers, self._raw = status_code, headers, raw

    async def aiter_raw(self):
        yield self._raw

    async def aread(self):
        return self._raw

    async def aclose(self):
        return None


_CAUSE_CODES = (  # (substring of the lowercased refusal text, token); first match wins
    ("device_busy", "device_busy"), ("did not grant", "device_busy"), ("busy", "device_busy"),
    ("held", "device_busy"), ("no polyasr target", "no_capacity"), ("no speech target", "no_capacity"),
    ("no target", "no_capacity"), ("no attempt", "no_capacity"), ("timeout", "timeout"),
    ("timed out", "timeout"), ("upstream_closed", "upstream_closed"), ("connect", "unreachable"),
)


_ENGINE_REFUSED = re.compile(r"engine_refused_[0-9]{3}")


def cause_code(text) -> "str | None":
    """The refusal text boiled down to a short lowercase token (`device_busy`,
    `no_capacity`, ...), or `refused` when nothing known matches. The ROUTE log
    keeps the token next to the free text so a consumer that must not carry
    engine ids or hosts (the hub's `asr_outcomes.cause`) joins on the token."""
    if text is None or text == "":
        return None
    low = str(text).lower()
    if _ENGINE_REFUSED.fullmatch(low):   # already a bounded token (`engine_refused_<status>`)
        return low
    for needle, code in _CAUSE_CODES:
        if needle in low:
            return code
    return "refused"


def route_row(ctx: dict, router_id: str, outcome: str, status: int,
              now: "float | None" = None, cause: "str | None" = None) -> dict:
    """The router's own record of a request it placed, for the ROUTE log (kept
    apart from the demand log: its readers count a record as a request served,
    and the target serves it). Joined to the target's demand record by
    `request_id`."""
    now = time.time() if now is None else now
    return {"ts": ctx["t0"], "role": "router", "router_id": router_id,
            "request_id": ctx.get("request_id"), "principal": ctx.get("principal"),
            "owner_ns": ctx.get("owner_ns"),
            "requirement_hash": ctx.get("requirement_hash"),
            "fleet_route": ctx.get("fleet_route"), "outcome": outcome,
            "http_status": status, "elapsed_ms": round((now - ctx["t0"]) * 1000, 1),
            "cause": (str(cause)[:200] if cause else None), "cause_code": cause_code(cause)}


def warm_elsewhere(view: "dict | None", self_base: str) -> "frozenset[str]":
    """Unit kinds another HOST holds resident on a ready node. Not another node of this
    host: whatever wants this machine's cards may want that one too. Nor a copy under a drain:
    two hosts each making room would count on each other and leave no copy."""
    out: set = set()
    for host in ((view or {}).get("hosts") or {}).values():
        nodes = [n for n in (host or {}).get("nodes") or [] if isinstance(n, dict)]
        if any(_same(str(n.get("peer") or "").removesuffix("/livestack"), self_base) for n in nodes):
            continue
        out.update(u["kind"] for n in nodes if n.get("ready") is True
                   for u in n.get("units") or []
                   if isinstance(u, dict) and u.get("kind") and u.get("resident") is True
                   and u.get("fenced") is not True)
    return frozenset(out)


def _same(a: str, b: str) -> bool:
    return a.rstrip("/") == b.rstrip("/")
