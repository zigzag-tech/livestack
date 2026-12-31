"""The localhost router: a facade with zero units.

Run it on every machine that SENDS inference requests and holds no GPU. Callers
point their `base_url` at `http://127.0.0.1:8188/v1`; the router ranks the fleet
(`fleet_route.choose`) from its own region's vantage and forwards the request
straight to the serving node, so a burst of requests never takes a detour via a
central node (and, cross-region, never crosses the ocean to ask where to go).

What it is not, by construction:

* **Not a fleet node.** It never calls `attach()`, announces, or registers, so
  the fleet view never lists it and it can never be ranked as a target.
* **Not a credential holder.** It forwards the caller's `Authorization` /
  `X-YakGrid-Owner` headers unchanged and attaches no fleet token, even when
  YAKGRID_LLM_FLEET_TOKEN is set in its environment. (It may READ the principal
  table to resolve a caller's region allowance; it is not a bearer of it.)
* **Not an authority.** It routes on a TTL'd view; the target validates
  (`409 route_stale`), and the router retries once (`fleet_route.send_routed`).

The request language is parsed by `request_language`, the same code the facade
runs, so a clause cannot mean one thing here and another at the target.

Run: `python router.py` (YAKGRID_LLM_FLEET_URL required; LIVESTACK_NODE_REGION
names the vantage; YAKGRID_ROUTER_HOST/PORT default 127.0.0.1:8188).
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import socket
import subprocess
import sys
import time
from collections import Counter
from urllib.parse import parse_qsl, urlencode

import httpx
from bounded_text import bounded_text
from unit_queue import urgency_of, view_for_urgency, wait_budget
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.exceptions import RequestValidationError

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import fleet_route as fr  # noqa: E402
from livestack_node import placement  # noqa: E402
from livestack_node.decisions.simple_jev import MAX_QUESTIONS, branch_chat  # noqa: E402
from own_sends import OwnSends  # noqa: E402
import requester_listener  # noqa: E402
from fleet_embed import (AmbiguousEmbedder, NetDistance, embed_nodes,  # noqa: E402
                         seed_embed_nodes, pick_all as pick_embed_all)
from request_language import derived_requirements, requirement_from  # noqa: E402
from livestack_node import request_log as _request_log  # noqa: E402
from livestack_node.embedding import QUERY_MAX_INPUTS  # noqa: E402
from livestack_node.demand_log import demand_log_from_env, owner_namespace, requirement_hash  # noqa: E402
from livestack_node.fleet_auth import (AuthError, bearer_token, effective_regions,  # noqa: E402
                                       principal_for, principals_from_env, resolve_owner)
from livestack_node.client import satisfies as inventory_satisfies  # noqa: E402
from livestack_node.preferences import (PreferenceError, parse_preference_list)  # noqa: E402
from livestack_node.requirements import split_key  # noqa: E402

ROUTER_ID = os.environ.get("YAKGRID_ROUTER_ID", "").strip() or f"router-{socket.gethostname()}"
FLEET_URL = os.environ.get("YAKGRID_LLM_FLEET_URL", "").strip()
# A comma list names fallbacks, in order: the first source with a usable view serves.
# One source was a single point of failure: 2026-12-04 the cn speech router's only
# fleet broker hit EMFILE and every dictation was refused for two hours.
def _fleet_urls():
    return [u.strip() for u in FLEET_URL.split(",") if u.strip()]


ACTIVE_FLEET_URL = (_fleet_urls() or [""])[0]
_fleet_state = {"active": None, "lost": ()}


VIEW_STICK_MAX_S = float(os.environ.get("YAKGRID_ROUTER_VIEW_STICK_MAX_S", "30") or 30)


def _active_view():
    """(url, view) from the first fresh fleet source in configured order, or (None, None).
    Two brokers in different regions mark cross-ocean probes `suspect` differently:
    switching to whichever cached view is 0.2s newer flips node eligibility on every
    refresh and logs `router_fleet_source` each time. Stick to configured order while
    that source's view age is <= VIEW_STICK_MAX_S; only then pick the freshest fallback.
    A change of source or lost set is logged once as `router_fleet_source`, never silently."""
    global ACTIVE_FLEET_URL
    urls = _fleet_urls()
    pairs = [(url, fr.fleet_view(url)) for url in urls]
    lost = [url for url, v in pairs if v is None]
    usable = [(url, v) for url, v in pairs if v is not None]
    ages = {url: fr.view_age_s(url) for url, _ in usable}
    fresh = [(url, v) for url, v in usable if ages[url] is not None and ages[url] <= VIEW_STICK_MAX_S]
    if fresh:
        chosen, view = fresh[0]
        age = ages[chosen]
    elif usable:
        chosen, view = min(usable, key=lambda p: (
            ages[p[0]] if ages[p[0]] is not None else float("inf"), urls.index(p[0])))
        age = ages[chosen]
    else:
        chosen, view, age = None, None, None
    stale = bool(age is None or age > VIEW_STICK_MAX_S)
    state = (chosen, tuple(lost), stale)
    if state != (_fleet_state["active"], _fleet_state["lost"], _fleet_state.get("stale")):
        _fleet_state.update(active=chosen, lost=tuple(lost), stale=stale)
        fr.log_line(json.dumps({"event": "router_fleet_source", "router_id": ROUTER_ID,
                          "state": ("ok" if not lost else "degraded" if chosen else "no_fleet_view"),
                          "active": chosen, "lost": lost,
                          "view_age_s": round(age, 1) if age is not None else None, "stale": stale}))
    if chosen:
        ACTIVE_FLEET_URL = chosen
    return chosen, view
REGION = os.environ.get("LIVESTACK_NODE_REGION", "").strip().lower()
BIND_HOST = os.environ.get("YAKGRID_ROUTER_HOST", "127.0.0.1")
PORT = int(os.environ.get("YAKGRID_ROUTER_PORT", "8188"))
# No node of this process is ever a target: a base URL no ranked row can equal.
SELF_BASE = f"router://{ROUTER_ID}"
OWN = OwnSends()        # what this router has running where (own_sends.py)
ROUTES = demand_log_from_env(f"{ROUTER_ID}-routes", log=fr.log_line)

app = FastAPI(title="yakgrid-router", version="1.0.0")
# Refresh the fleet view off the request path (see fleet_route.start_refresher); 0 turns it off.
# On by default: a slow federated `/fleet` otherwise blocks the loop and, cold, refuses requests.
VIEW_REFRESH_S = float(os.environ.get("YAKGRID_ROUTER_VIEW_REFRESH_S", "5") or 0)

# --- the client-facing error contract (benchday-nodes A.6) ----------------------
# Whatever answers a phone, directly or through a relay, must not name the fleet:
# no engine id, host, device-busy reason, attempt list, `Server` or `X-YakGrid-*`.
# Speech endpoints (/v1/audio/transcriptions, /ws/transcribe) are ALWAYS public;
# YAKGRID_ROUTER_PUBLIC_ERRORS=1 makes every path public (the speech router sets
# it; the loopback LLM router leaves it off because its callers are operators).
# The detail is not lost: it goes, with the request id, to the router's own log
# (`router_public_error`) and to the route/decision records.
PUBLIC_ALL = os.environ.get("YAKGRID_ROUTER_PUBLIC_ERRORS", "").strip().lower() in ("1", "true", "yes")
PUBLIC_VOCAB = {"unauthorized": 401, "rate_limited": 429, "too_large": 413,
                "bad_request": 400, "unavailable": 503}
# Response headers a client may receive from an upstream answer. Everything else
# (server, x-yakgrid-*, via, x-powered-by, ...) is dropped.
PUBLIC_HEADER_ALLOW = frozenset({"content-type", "content-encoding", "cache-control"})
PUBLIC_RETRY_DEFAULT_S = 30
_REQUEST_ID_OK = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _request_id(raw) -> str:
    """The caller's X-Request-Id when it is a short token, else a fresh one: the
    id is echoed to the client and written to logs, so it is never free text."""
    raw = (raw or "").strip()
    return raw if _REQUEST_ID_OK.match(raw) else fr.new_request_id()


def _refusal_text(detail) -> str:
    """The server-side cause of a refusal: a route_failed's last attempt, else the
    detail text. Goes to the ROUTE log only (`cause`, `cause_code`), never to a client."""
    if isinstance(detail, dict):
        attempts = detail.get("attempts") or []
        return str(attempts[-1].get("result") if attempts else detail.get("error") or "")
    return str(detail or "")


def _vocab_code(status: int) -> str:
    if status in (401, 403):
        return "unauthorized"
    if status == 429:
        return "rate_limited"
    if status == 413:
        return "too_large"
    if 400 <= status < 500:
        return "bad_request"
    return "unavailable"


WARM_PATH = "/v1/audio/warm"


def _is_public(path: str) -> bool:
    return PUBLIC_ALL or path in ("/v1/audio/transcriptions", WARM_PATH)


def _log_public_error(request_id: str, surface: str, status: int, code: str, detail) -> None:
    """Rule 13: the cause stays diagnosable by request id, in the server-side log."""
    try:
        text = detail if isinstance(detail, str) else json.dumps(detail, default=str)
    except Exception:
        text = repr(detail)
    fr.log_line(json.dumps({"event": "router_public_error", "router_id": ROUTER_ID,
                      "request_id": request_id, "surface": surface, "status": status,
                      "code": code, "detail": text[:2000]}))


def _retry_after_s(headers) -> int:
    ra = (headers or {}).get("Retry-After") or (headers or {}).get("retry-after")
    try:
        return int(max(1, min(300, float(ra))))
    except (TypeError, ValueError):
        return PUBLIC_RETRY_DEFAULT_S


def _public_response(request_id: str, status: int, detail, headers=None, surface="http"):
    code = _vocab_code(status)
    out_status = PUBLIC_VOCAB[code]
    _log_public_error(request_id, surface, status, code, detail)
    out_headers = {"x-request-id": request_id}
    if code == "unavailable" or (code == "rate_limited" and any(
            k.lower() == "retry-after" for k in (headers or {}))):
        out_headers["Retry-After"] = str(_retry_after_s(headers))
    return JSONResponse({"error": code, "request_id": request_id},
                        status_code=out_status, headers=out_headers)


@app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, exc: StarletteHTTPException):
    if _is_public(request.url.path):
        rid = getattr(request.state, "request_id", None) or _request_id(request.headers.get("x-request-id"))
        return _public_response(rid, exc.status_code, exc.detail, exc.headers)
    from fastapi.exception_handlers import http_exception_handler
    return await http_exception_handler(request, exc)


@app.exception_handler(RequestValidationError)
async def _validation_error(request: Request, exc: RequestValidationError):
    if _is_public(request.url.path):
        rid = getattr(request.state, "request_id", None) or _request_id(request.headers.get("x-request-id"))
        return _public_response(rid, 400, str(exc.errors())[:500])
    from fastapi.exception_handlers import request_validation_exception_handler
    return await request_validation_exception_handler(request, exc)


@app.exception_handler(Exception)
async def _unhandled_error(request: Request, exc: Exception):
    """A bug on a public path is still answered from the fixed vocabulary: the
    framework default is a bare text body and (in debug) a traceback."""
    rid = getattr(request.state, "request_id", None) or _request_id(request.headers.get("x-request-id"))
    if _is_public(request.url.path):
        return _public_response(rid, 500, f"{type(exc).__name__}: {exc}", surface="unhandled")
    return JSONResponse({"detail": "Internal Server Error"}, status_code=500)


# ONE pooled client to the serving nodes per router process (per event loop, so a
# test client's own loop gets its own). A new connection per request cost a TCP
# handshake plus slow start before the body arrived, on relayed links measured at
# 100-1,600 ms round trips. The pool idles a connection out BEFORE a serving
# node's uvicorn does (timeout_keep_alive 5 s, counted from its side, which is a
# one-way delay ahead of ours): reusing one the node has just closed fails the
# request instead of saving a handshake.
UPSTREAM_KEEPALIVE_S = float(os.environ.get("YAKGRID_ROUTER_KEEPALIVE_S", "3"))
_upstream_client: "tuple | None" = None   # (loop, httpx.AsyncClient)
# Hop-by-hop headers describe one connection (RFC 9110 7.6.1); a node's
# `connection: close` relayed to the caller would end ITS keep-alive too.
HOP_HEADERS = {"connection", "keep-alive", "content-length", "transfer-encoding"}


def _upstream() -> httpx.AsyncClient:
    global _upstream_client
    import asyncio
    loop = asyncio.get_running_loop()
    if _upstream_client is None or _upstream_client[0] is not loop or _upstream_client[1].is_closed:
        _upstream_client = (loop, httpx.AsyncClient(limits=httpx.Limits(
            max_connections=64, max_keepalive_connections=16, keepalive_expiry=UPSTREAM_KEEPALIVE_S)))
    return _upstream_client[1]


_initial_view = None
_refreshers = []


async def _wait_for_initial_view():
    # Every operation has the same deadline, including those arriving after a
    # failed first fetch. Cancellation affects only this call's event waiter.
    if _initial_view is None:
        return
    available, deadline = _initial_view
    remaining = deadline - time.monotonic()
    if available.is_set() or remaining <= 0:
        return
    try:
        await asyncio.wait_for(available.wait(), remaining)
    except asyncio.TimeoutError:
        # Continue to the normal cache read, which records no_fleet_view on failure.
        return


@app.on_event("shutdown")
async def _close_upstream():
    global _upstream_client, _initial_view
    _initial_view = None
    for stop in _refreshers:
        stop.set()
    _refreshers.clear()
    if _upstream_client is not None:
        client, _upstream_client = _upstream_client[1], None
        await client.aclose()


@app.on_event("startup")
async def _start_view_refresher():
    global _initial_view
    urls = _fleet_urls()
    if VIEW_REFRESH_S <= 0 or not urls:
        return
    timeout = float(os.environ.get("YAKGRID_ROUTER_VIEW_TIMEOUT_S", str(fr.FLEET_FETCH_TIMEOUT_S)))
    loop, available = asyncio.get_running_loop(), asyncio.Event()
    _initial_view = available, time.monotonic() + min(timeout, 3.0)

    def signal_view():
        try:
            loop.call_soon_threadsafe(available.set)
        except RuntimeError:
            if not loop.is_closed():
                raise

    for url in urls:
        _refreshers.append(fr.start_refresher(url, VIEW_REFRESH_S, timeout, on_first_view=signal_view))
    # Fetchers have registered their URLs, so this can only read the cache.
    # An overlapping lifetime can already have a valid, unexpired view.
    if any(fr.fleet_view(url) is not None for url in urls):
        available.set()


def _revision() -> str:
    env = os.environ.get("YAKGRID_ROUTER_REV", "").strip()
    if env:
        return env
    try:
        return subprocess.run(["git", "-C", os.path.dirname(os.path.realpath(__file__)),
                               "rev-parse", "HEAD"],
                              capture_output=True, text=True, timeout=5).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


REVISION = _revision()
_PRINCIPALS = principals_from_env(log=fr.log_line)


# When set (e.g. `polyasr`), /health answers "can this router place that kind NOW":
# 503 + the ranking's reason when no eligible node exists. A relay probes its
# upstream's /health to decide whether the target is up; a router that said `ok`
# with nothing behind it would advertise a dead door.
HEALTH_KIND = os.environ.get("YAKGRID_ROUTER_HEALTH_KIND", "").strip()


def _unit_kind_for_kind(kind):
    return "asr_first_speaker" if kind in ("polyasr_first_speaker", "asr_first_speaker") else kind


def _dictation_unit():
    return "asr_first_speaker" if _unit_kind_for_kind(DICTATION_KIND) == "asr_first_speaker" else None


_health_log_state = {"at": 0.0, "sig": None}


def _log_health_unavailable(kind, reason, rec=None):
    reasons = Counter(str(c.get("reason") or "unknown") for c in ((rec or {}).get("filtered") or [])
                      if isinstance(c, dict))
    top = reasons.most_common(5)
    sig = tuple(name for name, _ in top)
    now = time.monotonic()
    if _health_log_state["at"] and now - _health_log_state["at"] < 60.0 and sig == _health_log_state["sig"]:
        return
    _health_log_state.update(at=now, sig=sig)
    fr.log_line(json.dumps({"event": "router_health_unavailable", "kind": kind,
                            "unit_kind": _unit_kind_for_kind(kind), "reason": str(reason)[:200],
                            "top_reasons": [[name, count] for name, count in top],
                            "filtered_total": sum(reasons.values()),
                            "view_ages_s": {u: fr.view_age_s(u) for u in _fleet_urls()}}))


@app.get("/health")
def health():
    """Version, region and fleet URL: what a rollout checks. `units` is empty on
    purpose -- peers probing `/health` for a resident unit find nothing here."""
    body = {"status": "ok", "role": "router", "router_id": ROUTER_ID,
            "revision": REVISION, "contract": fr.ROUTE_CONTRACT, "region": REGION or None,
            "fleet_url": FLEET_URL or None, "units": {}}
    if requester_listener.active:
        body["listener_handoff"] = requester_listener.PROTOCOL
    if PUBLIC_ALL:
        # What a probe behind a public edge may read: up or not. The router id,
        # region and fleet URL name the fleet; the revision stays for rollout readback.
        body = {"status": "ok", "revision": REVISION}
    if not HEALTH_KIND and _initial_view is None:
        return body
    if HEALTH_KIND and not PUBLIC_ALL:
        body["health_kind"] = HEALTH_KIND
    _src, view = _active_view()
    if not PUBLIC_ALL:
        body["fleet_source"] = _fleet_state["active"]
        body["fleet_sources_lost"] = list(_fleet_state["lost"])
    if view is None:
        _log_health_unavailable(HEALTH_KIND or "health", "no fleet view")
        if PUBLIC_ALL:
            _log_public_error("health", "health", 503, "unavailable", "no fleet view (unreachable or stale)")
            return JSONResponse({"error": "unavailable"}, status_code=503,
                                headers={"Retry-After": str(PUBLIC_RETRY_DEFAULT_S)})
        return JSONResponse({**body, "status": "no_fleet_view",
                             "detail": "no fleet view (unreachable or stale)"}, status_code=503)
    if not HEALTH_KIND:
        return body
    target, rec = fr.choose(view, None, [], SELF_BASE, kind=_unit_kind_for_kind(HEALTH_KIND))
    if not target:
        _log_health_unavailable(HEALTH_KIND, rec.get("reason"), rec)
        if PUBLIC_ALL:
            _log_public_error("health", "health", 503, "unavailable", str(rec.get("reason")))
            return JSONResponse({"error": "unavailable"}, status_code=503,
                                headers={"Retry-After": str(PUBLIC_RETRY_DEFAULT_S)})
        return JSONResponse({**body, "status": "no_provider", "detail": str(rec.get("reason"))[:300]},
                            status_code=503)
    if not PUBLIC_ALL:
        body["providers"] = len(rec.get("targets") or [])   # pool size names the fleet
    return body


def _principal(request: Request):
    try:
        token = bearer_token(request.headers.get("authorization"))
        return principal_for(_PRINCIPALS, token) if _PRINCIPALS and token else None
    except Exception:
        return None


def _embed_owner(request: Request) -> "str | None":
    """The owner an embeddings request runs as, decided by its credential only.

    Anonymous callers (auth off or no bearer token) have no owner: nodes carrying
    a `scope` grant are not for them. A principal token never lets a caller widen
    its owner by asserting one in headers it is not allowed to name."""
    p = _principal(request)
    if p is None:
        return None
    try:
        return resolve_owner(p, request.headers.get("x-yakgrid-owner"))
    except AuthError as e:
        raise HTTPException(status_code=e.status, detail=f"yakgrid: {e.detail}")


MIN_DECODE_TOK_S = float(os.environ.get("YAKGRID_ROUTER_MIN_DECODE_TOK_S", "0") or 0)


def _plan(path: str, body):
    """(requirement, prefer, kind) for a request."""
    if path in SPEECH_PATHS:
        # A speech request's body is audio (multipart), so the kind comes from
        # the endpoint, exactly as `embeddings` derives `class=embed`. Nothing
        # else is asked of the caller: the fleet view already knows readiness,
        # busy windows, region distance and load.
        return None, [], SPEECH_PATHS[path]
    requirement, prefer = None, []
    parsed = body if isinstance(body, dict) else {}
    if parsed:
        requirement = requirement_from(parsed)
        try:
            prefer = parse_preference_list(parsed.get("yakgrid_prefer"))
        except PreferenceError as e:
            raise HTTPException(status_code=400, detail=f"yakgrid: {e}")
    derived = derived_requirements(path, parsed)
    if path == "classifier":
        model = str(parsed.get("model") or "").strip()
        if requirement is None and model and model != "local":
            requirement = {f"adapter.{model}": True}
        derived = {"class": "llm"}
    requirement = {**(requirement or {}), **derived} if (requirement or derived) else None
    kind = "embed" if (derived or {}).get("class") == "embed" else "llm"
    # A caller that states no floor gets the operator's. Background work has time.
    if (kind == "llm" and MIN_DECODE_TOK_S > 0 and parsed.get("yakgrid_urgency") != "background"
            and not any(split_key(k)[0] == "decode_tok_s" for k in requirement or {})):
        requirement = {**(requirement or {"class": "llm"}), "decode_tok_s>=": MIN_DECODE_TOK_S}
    return requirement, prefer, kind


def _regions(request: Request, body):
    asked = body.get("yakgrid_regions") if isinstance(body, dict) else None
    try:
        return effective_regions(_principal(request), asked)
    except AuthError as e:
        raise HTTPException(status_code=e.status, detail=f"yakgrid: {e.detail}")


def _view():
    if not FLEET_URL:
        raise HTTPException(status_code=503, detail="yakgrid-router: YAKGRID_LLM_FLEET_URL is not set")
    _src, view = _active_view()
    if view is None:
        raise HTTPException(
            status_code=503,
            detail=f"yakgrid-router: no fleet view from {', '.join(_fleet_urls())} (unreachable, and the last "
                   f"good view is older than {fr.STALE_MAX_S:.0f}s)")
    return view


def _record(ctx: dict, view_url: str, rec: dict, trigger: str, regions_source: str) -> None:
    age = fr.view_age_s(view_url)
    rec.update(trigger=trigger, request_id=ctx["request_id"], regions_source=regions_source,
               view_age_s=age, view_stale=bool(age is not None and age > 10.0))
    ctx["fleet_route"] = rec


def _expected_tokens(body, path="chat/completions"):
    # Simple Jev and Jemm each emit one token per question. Charge that
    # same bound to placement and to this router's outstanding sends.
    # Full request validation remains with the serving node.
    if path == "classifier" and isinstance(body, dict):
        questions = body.get("questions")
        if isinstance(questions, dict) and 0 < len(questions) <= MAX_QUESTIONS:
            return len(questions)
    for key in ("max_completion_tokens", "max_tokens"):
        v = body.get(key) if isinstance(body, dict) else None
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            return v
    return None


def _explicit_wait(kind, body):
    if kind == "llm" and isinstance(body, dict) and "yakgrid_max_wait_s" in body:
        try:
            return wait_budget(body)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    return None


# Bound work on the router before expanding a prompt. The engine queue
# independently applies its text byte limit to the rendered chat.
_CLASSIFIER_PREVIEW_BYTES = 16 * 1024
_SIMPLE_FIELDS = frozenset({"model", "state", "questions", "yakgrid_urgency", "yakgrid_max_wait_s",
                            "yakgrid_prefer", "yakgrid_requires", "yakgrid_regions"})


def _short_classifier(body, wire_bytes):
    """Only an ordinary one-branch state request can use the chat offer."""
    if not (0 < wire_bytes <= _CLASSIFIER_PREVIEW_BYTES and isinstance(body, dict)
            and "state" in body and body.keys() <= _SIMPLE_FIELDS):
        return False
    questions = body.get("questions")
    if not isinstance(questions, dict) or len(questions) != 1:
        return False
    state = body["state"]
    evidence = state.get("evidence") if isinstance(state, dict) else None
    if isinstance(evidence, list) and any(isinstance(item, dict) and "image" in item for item in evidence):
        return False
    try:
        chat, _ = branch_chat(body, next(iter(questions)))
    except (ValueError, RecursionError):
        # An invalid request cannot establish eligibility. The serving
        # classifier owns the public validation response, as before.
        return False
    return bounded_text(chat)


def _bounded_generation(path, body):
    return (path == "chat/completions" and isinstance(body, dict)
            and body.get("max_tokens") == 200 and bounded_text(body))


def _single_classifier(path, body):
    return (path == "classifier" and isinstance(body, dict) and
            isinstance(body.get("questions"), dict) and len(body["questions"]) == 1)


def _request_view(kind, body, path="chat/completions", *, wire_bytes=0):
    if kind != "llm":
        return _view()
    try:
        urgency = urgency_of(body if isinstance(body, dict) else None)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # Price sends newer than the sample against the slots this caller can use.
    short = ((path == "chat/completions" and bounded_text(body)) or
             (path == "classifier" and _short_classifier(body, wire_bytes)))
    view = view_for_urgency(_view(), urgency, short)
    if _single_classifier(path, body):
        return OWN.correct(view, single_classifier=True)
    return OWN.correct(view)


@app.post("/yakgrid/route")
async def route_explain(request: Request):
    """DRY RUN: where this chat request would be sent, and why. Sends nothing."""
    if PUBLIC_ALL:      # it names engines and hosts: operator-only, never on a public router
        raise HTTPException(status_code=404, detail="route explain disabled on a public router")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="yakgrid: body must be JSON")
    requirement, prefer, kind = _plan("chat/completions", body)
    regions, source = _regions(request, body)
    await _wait_for_initial_view()
    _tgt, rec = fr.choose(_request_view(kind, body), requirement, prefer, SELF_BASE, kind=kind,
                          expected_tokens=_expected_tokens(body), regions=regions,
                          max_wait_s=_explicit_wait(kind, body),
                          bounded_generation=_bounded_generation("chat/completions", body))
    ctx = {"request_id": request.headers.get("x-request-id") or fr.new_request_id()}
    _record(ctx, ACTIVE_FLEET_URL, rec, "router", source)
    return JSONResponse({"router": ROUTER_ID, "revision": REVISION, "requirement": requirement,
                         "prefer": prefer, "fleet": rec})


# --- warm hint: POST /v1/audio/warm ----------------------------------------------
# A cheap "a dictation is probably coming" signal the hub (or the relay) sends when a
# person opens the app / fetches the ASR manifest. The router asks the likely
# provider(s) to be ready by doing what a real session does: opening a short
# /ws/transcribe session on them (a `start` frame), which is request-driven
# admission -- YakGrid's planner grants it, warms the provider, and the idle policy
# alone decides when it is released again. Nothing is pinned or preloaded, the
# router holds no fleet credential (the caller's own bearer / query is forwarded, as
# for a real session), and it never calls a node's control surface.
#
# The synthetic session lives only as long as the load: a node announces a cold
# admission with `warming` frames about once a second; when none has arrived for
# PREWARM_SETTLE_S (or PREWARM_MAX_S has passed) the session is closed and the
# provider's ordinary idle timer starts. Closing releases the hold at once, so the
# provider stays warm for exactly its normal idle window and no longer.
# Answer: always 202 {"status":"accepted"} for an authenticated caller, whatever
# was or was not started (a probe learns nothing about the fleet).
PREWARM_TARGETS = max(1, min(2, int(os.environ.get("YAKGRID_ROUTER_PREWARM_TARGETS", "1") or 1)))
PREWARM_MAX_S = float(os.environ.get("YAKGRID_ROUTER_PREWARM_MAX_S", "60"))
PREWARM_SETTLE_S = float(os.environ.get("YAKGRID_ROUTER_PREWARM_SETTLE_S", "2.5"))
# A provider asked within this window (or still being asked) is not asked again.
PREWARM_COOLDOWN_S = float(os.environ.get("YAKGRID_ROUTER_PREWARM_COOLDOWN_S", "30"))
PREWARM_MAX_INFLIGHT = int(os.environ.get("YAKGRID_ROUTER_PREWARM_MAX_INFLIGHT", "4"))
_prewarm_last: "dict[str, float]" = {}      # target -> when it was last asked (bounded: see _prewarm_gate)
_prewarm_inflight: set = set()
_prewarm_tasks: set = set()


def _prewarm_gate(target: str) -> "str | None":
    """Why this target is not asked now, or None to go ahead. Also bounds the
    memory: entries older than the cooldown are dropped on every call."""
    now = time.time()
    for t in [t for t, at in _prewarm_last.items() if now - at > PREWARM_COOLDOWN_S]:
        del _prewarm_last[t]
    if target in _prewarm_inflight:
        return "in flight"
    if target in _prewarm_last:
        return "cooldown"
    if len(_prewarm_inflight) >= PREWARM_MAX_INFLIGHT:
        return "too many in flight"
    return None


def _prewarm_event(rid: str, target: str, outcome: str, t0: float, **extra) -> None:
    fr.log_line(json.dumps({"event": "router_prewarm", "router_id": ROUTER_ID, "request_id": rid,
                      "target": target, "outcome": outcome,
                      "ms": round((time.time() - t0) * 1000, 1), **extra}))


async def _prewarm_one(rid: str, target: str, query: str, unit: "str | None" = None) -> None:
    import asyncio
    import websockets
    t0 = time.time()
    _prewarm_inflight.add(target)
    _prewarm_last[target] = t0
    up = None
    outcome, saw = "settled", 0
    try:
        url = target.replace("http://", "ws://", 1).replace("https://", "wss://", 1) + WS_PATH
        up = await asyncio.wait_for(_upstream_ws_connect(url, query, unit), 5) if unit else \
            await asyncio.wait_for(websockets.connect(url + (f"?{query}" if query else ""), max_size=None), 5)
        start_frame = {"type": "start", "protocol": 1, "sessionId": f"warm-{rid[:32]}"}
        if unit:
            start_frame["unit"] = unit
        await up.send(json.dumps(start_frame))
        while True:
            left = PREWARM_MAX_S - (time.time() - t0)
            if left <= 0:
                outcome = "max"
                break
            try:
                msg = await asyncio.wait_for(up.recv(), min(left, PREWARM_SETTLE_S))
            except asyncio.TimeoutError:
                break                       # quiet: admitted (or already warm)
            typ, _clean = _client_frame(msg)
            if typ == "warming":
                saw += 1
            elif typ == "error":
                outcome = "refused"
                _prewarm_last.pop(target, None)         # a refusal is not a reason to wait 30 s
                fr.mark_busy(ACTIVE_FLEET_URL, target)
                _log_public_error(rid, "prewarm", 503, "unavailable", {"target": target, "frame": str(msg)[:300]})
                break
    except Exception as e:  # noqa: BLE001 - a hint never raises; the cause goes to the journal
        outcome = "failed"
        _prewarm_last.pop(target, None)
        _log_public_error(rid, "prewarm", 503, "unavailable", f"{type(e).__name__}: {e or '(no message)'}")
    finally:
        _prewarm_inflight.discard(target)
        if up is not None:
            try:
                await up.close()
            except Exception:
                pass
        _prewarm_event(rid, target, outcome, t0, warming_frames=saw)


@app.post(WARM_PATH)
async def audio_warm(request: Request):
    import asyncio
    rid = _request_id(request.headers.get("x-request-id"))
    request.state.request_id = rid
    # Authenticated: a configured principal table must recognise the caller; with
    # none configured (the speech router holds no table) a bearer or query
    # credential must at least be present -- the relay in front authenticates, and
    # the credential is forwarded to the node exactly as for a real session.
    if _PRINCIPALS:
        if _principal(request) is None:
            raise HTTPException(status_code=401, detail="yakgrid: warm hint needs a known principal")
    elif not (request.headers.get("authorization") or request.url.query):
        raise HTTPException(status_code=401, detail="yakgrid: warm hint needs a credential")
    regions, _src = _regions(request, None)
    await _wait_for_initial_view()
    view = _view()
    chosen: list = []
    for _ in range(PREWARM_TARGETS):
        target, _rec = _choose_dictation(view, regions=regions, exclude=chosen)
        if not target:
            break
        chosen.append(target)
    started = []
    for target in chosen:
        why_not = _prewarm_gate(target)
        if why_not:
            _prewarm_event(rid, target, "skipped", time.time(), why=why_not)
            continue
        task = asyncio.create_task(_prewarm_one(rid, target, request.url.query, unit=_dictation_unit()))
        _prewarm_tasks.add(task)
        task.add_done_callback(_prewarm_tasks.discard)
        started.append(target)
    return JSONResponse({"status": "accepted", "request_id": rid}, status_code=202,
                        headers={"x-request-id": rid})


# The classes this router routes by `require:` (chat, completions, classifier, embeddings).
MODEL_CLASSES = {"llm", "embed"}


def _derived_architecture(attrs: dict) -> dict:
    """What a unit takes and gives, from its declared attributes, for a unit whose node did
    not list it in its own /v1/models."""
    if attrs.get("class") == "embed":
        return {"input_modalities": ["text"], "output_modalities": ["embedding"]}
    return {"input_modalities": ["text", "image"] if attrs.get("vision") else ["text"],
            "output_modalities": ["text"]}


def _model_units(view: dict) -> "dict[str, list]":
    """unit kind -> [(node base, attributes)] for every fresh node in the view serving an
    llm or embed unit."""
    out: "dict[str, list]" = {}
    for host in (view.get("hosts") or {}).values():
        for node in (host or {}).get("nodes") or []:
            if node.get("state") != "fresh":
                continue
            base = str(node.get("peer") or node.get("base") or "").removesuffix("/livestack")
            if not base.startswith("http"):
                continue
            for u in node.get("units") or []:
                attrs = (u or {}).get("attributes") or {}
                if isinstance(u, dict) and u.get("kind") and attrs.get("class") in MODEL_CLASSES:
                    out.setdefault(u["kind"], []).append((base, attrs))
    return out


@app.get("/v1/models")
async def models(request: Request):
    """The units this router can route to, merged across the fleet: each node's own
    /v1/models entry (its `architecture`, e.g. input_modalities) where the node lists the
    unit, else one derived from the unit's attributes. Callers list models before choosing
    one (histo checks `architecture.input_modalities` for image), so a router that 404'd
    here could not stand in for a node."""
    import asyncio
    await _wait_for_initial_view()
    units = _model_units(_view())
    bases = sorted({b for rows in units.values() for b, _ in rows})
    headers = {k: v for k, v in request.headers.items()
               if k.lower() in {"authorization", "x-yakgrid-owner", "x-request-id"}}

    async def listed(base):
        try:
            r = await _upstream().get(f"{base}/v1/models", headers=headers, timeout=5.0)
            return (r.json().get("data") or []) if r.status_code == 200 else []
        except Exception:
            return []
    published: "dict[str, dict]" = {}
    for rows in await asyncio.gather(*(listed(b) for b in bases)):
        for m in rows:
            if isinstance(m, dict) and m.get("id") in units and m["id"] not in published:
                published[m["id"]] = m
    data = []
    for kind in sorted(units):
        attrs = units[kind][0][1]
        entry = dict(published.get(kind) or {"id": kind, "object": "model", "owned_by": "yakgrid",
                                              "architecture": _derived_architecture(attrs)})
        entry["yakgrid"] = {"attributes": attrs}
        data.append(entry)
    return {"object": "list", "data": data}


@app.post("/models/{align_model:path}/v1/align")
async def align_on_model(align_model: str, request: Request):
    """Only the node's configured aligner determines the model that runs."""
    if not align_model.strip("/ "):
        raise HTTPException(status_code=400, detail="alignment model is required")
    return await proxy("align", request)


@app.api_route("/v1/{path:path}", methods=["GET", "POST"])
async def proxy(path: str, request: Request):
    # PER-ACCOUNT ISOLATION. Nothing in this process is keyed by, or shared
    # between, accounts except the fleet's topology (the cached view): every
    # request carries its own caller's credential and owner assertion to the
    # target untouched, the route record is attributed to that caller, and no
    # response, body or identity is kept after the request.
    ctx = {"t0": time.time(), "request_id": _request_id(request.headers.get("x-request-id")),
           "owner_ns": owner_namespace(request.headers.get("x-yakgrid-owner"))}
    request.state.request_id = ctx["request_id"]
    try:
        ctx["principal"] = _request_log.principal_label(
            request.headers.get("authorization"), _PRINCIPALS)
    except Exception:
        ctx["principal"] = None
    raw = await request.body()
    try:
        return await _route(path, request, raw, ctx)
    except HTTPException as e:
        outcome = "abandoned" if e.status_code == 499 else "refused"
        ROUTES.record(**fr.route_row(ctx, ROUTER_ID, outcome, e.status_code, cause=_refusal_text(e.detail)))
        raise


# What the router routes. Anything else under /v1 is a facade-specific endpoint
# that only some nodes serve: forwarding it to whichever node ranks first would
# be a coin toss, so it is refused and named. `/v1/classifier` is routable because
# its `model` names the ADAPTER it scores with (`jemm`), which is a requirement
# (`adapter.jemm`) the ranking can match against each node's units.
# Speech endpoints the router places across hosts under /v1: path -> the fleet
# node KIND that serves it. Streaming ASR is `/ws/transcribe` and TTS is `/tts`
# (below); none is under /v1 (design: openspec change yakgrid-speech-routing). `align` is polyasr's forced alignment (each word of
# the audio with its start and end, POST /v1/align, served by every polyasr backend):
# a caller that needs word timings states it by the endpoint, as transcription does.
SPEECH_PATHS = {"audio/transcriptions": "polyasr", "align": "polyasr"}
# TTS is mounted at `/tts` and `/tts/{path}` (not under `/v1`) on polytts nodes.
# `voice_id` is matched against each node's `inventory["voice"]` list (not unit
# attributes) before ranking, so a node that cannot say it has the voice is
# never a candidate (openspec change yakgrid-speech-routing, task 3.2).
TTS_MOUNT = "/tts"
TTS_KIND = "polytts"


def _inventory_view(view: dict, key: str, value: str) -> dict:
    """Keep only nodes advertising the requested value, including on retry."""
    return {
        **view,
        "hosts": {
            hid: {**h, "nodes": [n for n in (h.get("nodes") or [])
                                 if inventory_satisfies(n.get("inventory"), key, value)]}
            for hid, h in (view.get("hosts") or {}).items()
        },
    }


@app.post(TTS_MOUNT)
@app.post(TTS_MOUNT + "/{path:path}")
async def tts_proxy(request: Request, path: str = ""):
    ctx = {"t0": time.time(), "request_id": _request_id(request.headers.get("x-request-id")),
           "owner_ns": owner_namespace(request.headers.get("x-yakgrid-owner"))}
    request.state.request_id = ctx["request_id"]
    try:
        ctx["principal"] = _request_log.principal_label(
            request.headers.get("authorization"), _PRINCIPALS)
    except Exception:
        ctx["principal"] = None
    raw = await request.body()
    try:
        return await _route(path, request, raw, ctx, mount=TTS_MOUNT)
    except HTTPException as e:
        outcome = "abandoned" if e.status_code == 499 else "refused"
        ROUTES.record(**fr.route_row(ctx, ROUTER_ID, outcome, e.status_code, cause=_refusal_text(e.detail)))
        raise
# The dictation placement kind. `polyasr_first_speaker` writes only the person who
# speaks first and places onto the `asr_first_speaker` unit: either a dedicated
# first-speaker node or a co-unit polyasr node carrying that unit row. It never
# falls back to an ordinary `asr` unit, which would write everybody it hears.
DICTATION_KIND = os.environ.get("YAKGRID_ROUTER_DICTATION_KIND", "").strip() or "polyasr"


def _choose_dictation(view: dict, exclude=(), prefer=None, **kw):
    """fr.choose for one dictation: engines of DICTATION_KIND only."""
    return fr.choose(view, None, WS_DEFAULT_PREFER if prefer is None else prefer, SELF_BASE,
                     kind=_unit_kind_for_kind(DICTATION_KIND), exclude=exclude, **kw)


# Optional operator override of the placement attempt policy for speech (the
# policy itself comes from the ranker, clamped: placement.clamp_attempt_policy).
SPEECH_ATTEMPTS = int(os.environ.get("YAKGRID_ROUTER_SPEECH_ATTEMPTS", "0"))
ROUTABLE = {"chat/completions", "completions", "embeddings", "classifier", *SPEECH_PATHS}


# This router's own distance to each embed node; the broker's probe_ms is the broker's.
EMBED_DISTANCE = NetDistance()
_EMBED_PINGS: "set[str]" = set()   # bases being pinged now; bounded by the view's embed nodes


async def _ping_embed_node(base: str) -> None:
    # Standard livestack_node facades mount under /livestack and answer 404 on
    # bare /health; without the second path a background ping never measured them.
    try:
        for path in ("/health", "/livestack/health"):
            started = time.monotonic()
            try:
                resp = await _upstream().get(f"{base}{path}", timeout=5.0)
            except Exception:
                return   # a node that does not answer stays unmeasured, so it stays last
            if resp.status_code < 400:
                EMBED_DISTANCE.record(base, (time.monotonic() - started) * 1000, None)
                return
    finally:
        _EMBED_PINGS.discard(base)


def _measure_embed_nodes(nodes: "list[dict]") -> None:
    import asyncio
    for base in EMBED_DISTANCE.unmeasured(nodes):
        if base not in _EMBED_PINGS:
            _EMBED_PINGS.add(base)
            asyncio.get_running_loop().create_task(_ping_embed_node(base))


async def _route_embeddings(request: Request, raw: bytes, body, requirement, ctx: dict):
    """An embeddings need goes to the fleet embed node that meets it -- by the
    facade's own rule (fleet_embed.pick_all): an embedding space is a data contract,
    so a need met by embedders of DIFFERENT models is a 400, never a choice by
    distance. The body is restated in the node's own terms (its model id).

    Nodes serving the same model are interchangeable, so a node that does not answer,
    or answers 5xx, passes the request to the next nearest one. Before this the router
    tried only the nearest, and callers (the Benchday hub) kept their own node picker
    to step around a dead one instead of stating the need here. The order is this
    router's own measured distance (fleet_embed.NetDistance). Bulk requests
    prefer a warm accelerator over a shared CPU with comparable measurements.

    YAKGRID_EMBED_SEED_PEERS adds this router's own unregistered seed nodes (read
    from their own `/livestack` endpoints, never from a shared broker); when any
    seed is live the fleet view is optional, so a private loopback embedder still
    serves while the fleet broker is unreachable. Node `scope` grants are enforced
    against the request credential's resolved owner (`_embed_owner`)."""
    owner = _embed_owner(request)
    seeds = await asyncio.to_thread(seed_embed_nodes)
    if seeds:
        try:
            fleet_nodes = embed_nodes([_view()])
        except HTTPException:
            fleet_nodes = []
        bases = {n["base"] for n in seeds}
        merged = list(seeds) + [n for n in fleet_nodes if n["base"] not in bases]
    else:
        merged = embed_nodes([_view()])
    payload = body if isinstance(body, dict) else {}
    inputs, workload = payload.get("input"), payload.get("workload")
    bulk = workload == "bulk" or (workload is None and isinstance(inputs, list) and len(inputs) > QUERY_MAX_INPUTS)
    try:
        matches = pick_embed_all(requirement or {"class": "embed"}, merged, owner=owner)
        nodes = EMBED_DISTANCE.order(matches, bulk=bulk)
        _measure_embed_nodes(nodes)
    except AmbiguousEmbedder as e:
        raise HTTPException(status_code=400, detail=f"yakgrid: {e}")
    if not nodes:
        raise HTTPException(status_code=503,
                            detail=f"yakgrid-router: no embed node meets {requirement}")
    headers = {k: v for k, v in request.headers.items()
               if k.lower() not in {"host", "content-length", fr.ROUTED_HEADER}}
    headers["x-request-id"] = ctx["request_id"]
    _stamp_region(headers)
    timeout = httpx.Timeout(float(os.environ.get("YAKGRID_LLM_PROXY_TIMEOUT", "300")))
    failures = []
    for node in nodes:
        ctx["fleet_route"] = {"decision": "forward", "chosen": node["base"], "kind": "embed",
                              "model": node["model"], "request_id": ctx["request_id"],
                              "trigger": "router", "contract_version": fr.ROUTE_CONTRACT}
        out = {**(body if isinstance(body, dict) else {}), "model": node["model"]}
        out.pop("yakgrid_requires", None)
        out.pop("yakgrid_regions", None)
        started = time.monotonic()
        try:
            resp = await fr.post_embedding(request, _upstream(), f"{node['base']}/v1/embeddings",
                                           json=out, headers=headers, timeout=timeout)
        except fr.CallerGone as exc:
            # The outer handler records a single abandoned route.
            raise HTTPException(status_code=499, detail="caller left during embedding") from exc
        except Exception as e:
            failures.append(f"{node['base']}: {type(e).__name__}: {e or '(no message)'}")
            ROUTES.record(**fr.route_row(ctx, ROUTER_ID, "failed", 502))
            continue
        if resp.status_code >= 500 and node is not nodes[-1]:
            failures.append(f"{node['base']}: HTTP {resp.status_code}")
            ROUTES.record(**fr.route_row(ctx, ROUTER_ID, "refused", resp.status_code))
            continue
        if resp.status_code < 400:
            EMBED_DISTANCE.record(node["base"], (time.monotonic() - started) * 1000,
                                  resp.headers.get("x-compute-ms"))
        ROUTES.record(**fr.route_row(ctx, ROUTER_ID, "ok" if resp.status_code < 400 else "refused",
                                     resp.status_code))
        from fastapi.responses import Response
        return Response(content=resp.content, status_code=resp.status_code,
                        media_type=resp.headers.get("content-type", "application/json"))
    raise HTTPException(status_code=502, detail="every embed node failed: " + "; ".join(failures))


def header_wait_s(raw) -> float:
    """The caller's `X-YakGrid-Wait-S`, forwarded to the node it lands on, which queues within
    it: the router waits for it too. A multipart upload (transcription, alignment) has no JSON
    body to carry `yakgrid_max_wait_s`, so before this the router cut a speech request at its
    default 300 s budget plus margin while the node was still honouring the caller's wait."""
    if raw is None or raw == "":
        return 0.0
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ValueError("X-YakGrid-Wait-S must be a number of seconds") from None
    if not math.isfinite(value) or not 0 <= value <= 3600:
        raise ValueError("X-YakGrid-Wait-S must be from 0 to 3600")
    return value


async def _route(path: str, request: Request, raw: bytes, ctx: dict, mount: str = "/v1"):
    is_tts = mount == TTS_MOUNT
    if not is_tts and path not in ROUTABLE:
        raise HTTPException(
            status_code=404,
            detail=f"yakgrid-router routes {', '.join(sorted(ROUTABLE))}; /v1/{path} is served "
                   f"by specific nodes, so call one directly")
    body = None
    if raw:
        try:
            body = json.loads(raw)
        except Exception:
            body = None
    try:
        budget = max(wait_budget(body), header_wait_s(request.headers.get("x-yakgrid-wait-s")))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    requirement, prefer, kind = (None, [], TTS_KIND) if is_tts else _plan(path, body)
    ctx["requirement_hash"] = requirement_hash(requirement)
    await _wait_for_initial_view()
    if kind == "embed":
        return await _route_embeddings(request, raw, body, requirement, ctx)
    regions, source = _regions(request, body)
    view = _request_view(kind, body, path, wire_bytes=len(raw))
    if is_tts:
        voice_id = str(body.get("voice_id") or "").strip() if isinstance(body, dict) else ""
        if voice_id:
            view = _inventory_view(view, "voice", voice_id)
    elif path == "align" and "align_model" in request.path_params:
        # PolyASR also serves plain transcription. Rank the alignment unit itself.
        kind = "align"
        view = _inventory_view(view, "align_model", request.path_params["align_model"])
    tokens = _expected_tokens(body, path)
    single = _single_classifier(path, body)
    bounded = _bounded_generation(path, body)
    queue_limit = _explicit_wait(kind, body)

    def choose(exclude=()):
        if path == "audio/transcriptions":
            return _choose_dictation(view, exclude, prefer, expected_tokens=tokens, regions=regions,
                                     max_wait_s=queue_limit)
        return fr.choose(view, requirement, prefer, SELF_BASE, kind=kind, expected_tokens=tokens,
                         regions=regions, exclude=exclude, max_wait_s=queue_limit,
                         single_classifier=single, bounded_generation=bounded)

    target, rec = choose()
    _record(ctx, ACTIVE_FLEET_URL, rec, "router", source)
    if not target:
        raise HTTPException(status_code=503,
                            detail=f"yakgrid-router: no {kind} target"
                                   + (f" in {'/'.join(regions)}" if regions else "")
                                   + f": {rec.get('reason')}")
    attempts: list = []
    rec["attempts"] = attempts
    speech = is_tts or path in SPEECH_PATHS

    def rechoose(tried):
        tgt, r = choose(tried)
        return tgt, (r.get("expect") or "cold")

    def spare(tried):
        return fr.spare_target(choose(tried)[1], tried)

    # Caller headers travel as they came: credentials and owner assertions are the
    # caller's, never replaced or supplemented by anything of ours. Only the request id and
    # entry region are added, for the node's request log.
    headers = {k: v for k, v in request.headers.items()
               if k.lower() not in {"host", "content-length", fr.ROUTED_HEADER}}
    headers["x-request-id"] = ctx["request_id"]
    _stamp_region(headers)
    params = dict(request.query_params)
    if path == "audio/transcriptions" and _dictation_unit():
        headers["x-yakgrid-unit"] = _dictation_unit()
        params["unit"] = _dictation_unit()
    if speech and SPEECH_ADMIT_WAIT_S and "x-yakgrid-wait-s" not in headers:
        headers["x-yakgrid-wait-s"] = SPEECH_ADMIT_WAIT_S
    timeout_s = (float(os.environ.get("YAKGRID_ROUTER_SPEECH_TIMEOUT_S", "300")) if speech
                 else budget + float(os.environ.get("YAKGRID_LLM_PROXY_TIMEOUT", "300")))
    timeout = httpx.Timeout(timeout_s)
    own = OWN.begin(target, tokens or fr.DEFAULT_EXPECTED_TOKENS, timeout_s, single_classifier=single,
                    warm_view=view if single and rec.get("expect") == "warm" else None, attempts=attempts)
    try:
        send = fr.send_routed(
            first=(target, rec.get("expect") or "cold"), rechoose=rechoose,
            router_id=ROUTER_ID, request_id=ctx["request_id"], method=request.method,
            path=path, body=raw, headers=headers, params=params,
            timeout=timeout, attempts=attempts,
            on_stale=lambda t: fr.mark_cold(ACTIVE_FLEET_URL, t),
            on_busy=lambda t: fr.mark_busy(ACTIVE_FLEET_URL, t),
            max_attempts=((SPEECH_ATTEMPTS if speech and SPEECH_ATTEMPTS > 0 else None)
                          or rec["placement"]["attempt_policy"]["max_attempts"]),
            retry_unavailable=speech, spare=spare if kind == "llm" else None,
            client=_upstream(), url_prefix=mount,
            wait_until=time.monotonic() + queue_limit if queue_limit else None)
        if speech:
            resp, _ = await send
        else:
            resp, _ = await fr.while_connected(request, send, fr.discard_routed)
    except BaseException as e:
        OWN.end(own)
        if isinstance(e, fr.CallerGone):
            raise HTTPException(status_code=499, detail="the caller went away") from e
        if not isinstance(e, fr.RouteFailed):
            raise
        placement.record_outcome(rec["placement"]["problem_id"], target=None, success=False,
                                 cause=(e.attempts[-1]["result"] if e.attempts else "no attempt")[:200],
                                 attempts=e.attempts,
                                 final_ms=round((time.time() - ctx["t0"]) * 1000, 1))
        # Exhaustion names every try and, when a node advertised a busy window,
        # when to come back: the reason a caller shows, never a bare 503.
        raise HTTPException(
            status_code=e.status, detail={"error": "route_failed", "attempts": e.attempts},
            headers={"Retry-After": str(int(e.retry_after_s))} if e.retry_after_s else None)

    if attempts:
        OWN.moved(own, attempts[-1]["target"])
    placement.record_outcome(
        rec["placement"]["problem_id"], target=(attempts[-1]["target"] if attempts else None),
        success=resp.status_code < 400, cause=None if resp.status_code < 400 else str(resp.status_code),
        first_byte_ms=round((time.time() - ctx["t0"]) * 1000, 1), attempts=attempts)

    async def relay():
        try:
            async for chunk in resp.aiter_raw():
                yield chunk
        finally:
            OWN.end(own)
            await resp.aclose()   # the pooled client stays open: never closed per request
            ROUTES.record(**fr.route_row(
                ctx, ROUTER_ID, "ok" if resp.status_code < 400 else "refused", resp.status_code))

    if _is_public(f"{mount}/{path}" if path else mount):
        if resp.status_code >= 400:
            # An engine's own refusal (its body can name devices, models, hosts) is
            # logged and answered from the fixed vocabulary.
            OWN.end(own)
            detail = (await resp.aread())[:500].decode("utf-8", "replace")
            await resp.aclose()
            # The cause is a bounded token (status only), never the engine's text.
            ROUTES.record(**fr.route_row(ctx, ROUTER_ID, "refused", resp.status_code,
                                         cause=f"engine_refused_{int(resp.status_code):03d}"))
            return _public_response(ctx["request_id"], resp.status_code, detail, dict(resp.headers))
        keep = {k: v for k, v in resp.headers.items() if k.lower() in PUBLIC_HEADER_ALLOW}
        keep["x-request-id"] = ctx["request_id"]
        return StreamingResponse(relay(), status_code=resp.status_code, headers=keep)

    return StreamingResponse(
        relay(), status_code=resp.status_code,
        headers={k: v for k, v in resp.headers.items() if k.lower() not in HOP_HEADERS})


# --- streaming ASR: /ws/transcribe ---------------------------------------------
# One declarative request (the socket's `start`), placed by YakGrid. The router
# opens the upstream socket on the best ranked polyasr node and relays frames.
# A node answers `started` at once and admits (or refuses: error frame + close
# 1013) AFTER that, so "refused" is only knowable for a short while: the session
# is UNCOMMITTED until the first message that is not started/resumed/warming
# arrives (a partial or final). While uncommitted every client frame is also kept
# (bounded: WS_REPLAY_MAX_BYTES), and a refusal (error frame, close 1013, connect
# failure) re-places the session on the next provider and REPLAYS them; the new
# node's `started` is swallowed because the client already has one. After commit
# a drop belongs to the client's own resume protocol (recognizedThroughSeq), not
# to placement: the router closes the client with the upstream's code.
WS_PATH = "/ws/transcribe"
WS_REPLAY_MAX_BYTES = int(os.environ.get("YAKGRID_ROUTER_WS_REPLAY_MAX_BYTES", str(4 * 1024 * 1024)))
# Native streaming is a PREFERENCE (owner decision 2026-11-04): a synthetic-stream
# engine (the Mac) stays eligible and wins on distance when it is the only/nearest.
# Interactive speech placement orders by YakGrid proximity/load ranker only: no
# unconditional asr.streaming=native preference (a slower native implementation
# must not beat a closer/faster synthetic one within a distance band).
WS_DEFAULT_PREFER: list = []

# Stall budgets for connected-but-unproductive speech upstreams. Active `warming`
# heartbeats and `started`/`resumed`/decode progress all reset `last_signal_at`, so
# a healthy cold model load is not cut off by the silence budget; the cold ceiling
# only bounds an endless warming stream.
SPEECH_COLD_ADMISSION_TIMEOUT_S = float(os.environ.get("YAKGRID_SPEECH_COLD_ADMISSION_TIMEOUT_S", "45"))
SPEECH_PRE_PARTIAL_TIMEOUT_S = float(os.environ.get("YAKGRID_SPEECH_PRE_PARTIAL_TIMEOUT_S", "5"))
SPEECH_PRE_COLD_PARTIAL_TIMEOUT_S = max(0.1, float(os.environ.get(
    "YAKGRID_SPEECH_PRE_COLD_PARTIAL_TIMEOUT_S", "20") or 20))
# With partials already shown the client's own coverage deadline is 20s: allow slow
# seals up to 12s. With NO partial seen the client gives up at 5s, so bail at 4s first.
SPEECH_STOP_FINAL_TIMEOUT_S = float(os.environ.get("YAKGRID_SPEECH_STOP_FINAL_TIMEOUT_S", "12"))
SPEECH_NO_PARTIAL_STOP_TIMEOUT_S = float(os.environ.get("YAKGRID_SPEECH_NO_PARTIAL_STOP_TIMEOUT_S", "4"))
# Upper bound on non-warming time after attach with audio sent and still no partial,
# even if ack/decodedSeq advances (prevents silent decode backlog from stalling forever).
SPEECH_NO_PARTIAL_MAX_S = float(os.environ.get("YAKGRID_SPEECH_NO_PARTIAL_MAX_S", "15"))
# Per-placement broker admission budget forwarded to the process-node facade.
SPEECH_ADMIT_WAIT_S = os.environ.get("YAKGRID_SPEECH_ADMIT_WAIT_S", "6").strip()
# Cross-socket failed-target memory (local router + explicit peer speech routers).
TARGET_COOLDOWN_TTL_S = float(os.environ.get("YAKGRID_SPEECH_TARGET_COOLDOWN_S", "45"))
SESSION_COOLDOWN_TTL_S = float(os.environ.get("YAKGRID_SPEECH_SESSION_COOLDOWN_S", "90"))
PEER_COOLDOWN_URLS = [u.strip().rstrip("/") for u in
                      os.environ.get("YAKGRID_SPEECH_PEER_COOLDOWNS", "").split(",") if u.strip()]
PEER_COOLDOWN_TOKEN = os.environ.get("YAKGRID_SPEECH_COOLDOWN_TOKEN", "").strip()

_TARGET_COOLDOWNS: dict = {}          # target base url -> wall-clock expiry
_SESSION_FAILURES: dict = {}          # logical sessionId -> {target: expiry}
_COOLDOWN_MAX_ENTRIES = 512
_cooldown_tasks: set = set()
_cooldown_client = None


def _prune_cooldowns(now: "float | None" = None) -> None:
    now = time.time() if now is None else now
    for t in [t for t, exp in list(_TARGET_COOLDOWNS.items()) if exp <= now]:
        _TARGET_COOLDOWNS.pop(t, None)
    if len(_TARGET_COOLDOWNS) > _COOLDOWN_MAX_ENTRIES:
        for t in sorted(_TARGET_COOLDOWNS, key=_TARGET_COOLDOWNS.get)[:len(_TARGET_COOLDOWNS) - _COOLDOWN_MAX_ENTRIES]:
            _TARGET_COOLDOWNS.pop(t, None)
    for sid in list(_SESSION_FAILURES.keys()):
        d = _SESSION_FAILURES[sid]
        for t in [t for t, exp in list(d.items()) if exp <= now]:
            d.pop(t, None)
        if not d:
            _SESSION_FAILURES.pop(sid, None)
    if len(_SESSION_FAILURES) > _COOLDOWN_MAX_ENTRIES:
        ordered = sorted(_SESSION_FAILURES, key=lambda s: max(_SESSION_FAILURES[s].values()))
        for s in ordered[:len(_SESSION_FAILURES) - _COOLDOWN_MAX_ENTRIES]:
            _SESSION_FAILURES.pop(s, None)


def _note_local_failure(target: str, session_id, ttl_s: float, session_ttl_s: float) -> None:
    target = str(target).rstrip("/")
    ttl_s = max(1.0, min(float(ttl_s), 120.0))
    session_ttl_s = max(1.0, min(float(session_ttl_s), 300.0))
    now = time.time()
    _TARGET_COOLDOWNS[target] = now + ttl_s
    if session_id:
        _SESSION_FAILURES.setdefault(str(session_id)[:128], {})[target] = now + session_ttl_s
    _prune_cooldowns(now)


async def _post_cooldown_peer(url: str, payload: dict) -> None:
    global _cooldown_client
    try:
        if _cooldown_client is None:
            _cooldown_client = httpx.AsyncClient(timeout=httpx.Timeout(2.0, connect=1.0))
        headers = ({"Authorization": f"Bearer {PEER_COOLDOWN_TOKEN}"} if PEER_COOLDOWN_TOKEN else {})
        await _cooldown_client.post(url, json=payload, headers=headers)
    except Exception:
        pass


def report_target_failure(target: str, session_id=None, ttl_s=None, session_ttl_s=None) -> None:
    """Record a stalled/failed engine target locally (cross-socket and by logical
    session) and fan out to configured peer YakGrid speech routers so a failover
    through another region's router does not immediately re-pick it."""
    ttl = TARGET_COOLDOWN_TTL_S if ttl_s is None else float(ttl_s)
    sttl = SESSION_COOLDOWN_TTL_S if session_ttl_s is None else float(session_ttl_s)
    _note_local_failure(target, session_id, ttl, sttl)
    try:
        fr.mark_busy(ACTIVE_FLEET_URL, target)
    except Exception:
        pass
    if not PEER_COOLDOWN_URLS or len(_cooldown_tasks) >= 64:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    payload = {"target": str(target).rstrip("/"),
               "session_id": str(session_id)[:128] if session_id else None,
               "ttl_s": max(1.0, min(float(ttl), 120.0)),
               "session_ttl_s": max(1.0, min(float(sttl), 300.0))}
    for base in PEER_COOLDOWN_URLS:
        task = asyncio.create_task(_post_cooldown_peer(f"{base}/yakgrid/speech-cooldown", payload))
        _cooldown_tasks.add(task)
        task.add_done_callback(_cooldown_tasks.discard)


@app.post("/yakgrid/speech-cooldown")
async def speech_cooldown(request: Request):
    if PEER_COOLDOWN_TOKEN and request.headers.get("authorization", "") != f"Bearer {PEER_COOLDOWN_TOKEN}":
        raise HTTPException(status_code=401, detail="unauthorized")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="invalid json") from None
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="expected json object")
    target = body.get("target")
    if not isinstance(target, str) or len(target) > 128 or not target.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="invalid target")
    sid = body.get("session_id")
    if sid is not None and (not isinstance(sid, str) or len(sid) > 128):
        raise HTTPException(status_code=400, detail="invalid session_id")
    try:
        ttl = max(1.0, min(float(body.get("ttl_s") or TARGET_COOLDOWN_TTL_S), 120.0))
        sttl = max(1.0, min(float(body.get("session_ttl_s") or SESSION_COOLDOWN_TTL_S), 300.0))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="invalid ttl") from None
    # Local merge only: never re-gossip an inbound report (prevents peer loops).
    _note_local_failure(target, sid, ttl, sttl)
    return {"status": "ok"}


def _choose_speech_target(view: dict, regions, session_id, tried: list):
    """Place speech excluding current-socket `tried`, session-failed targets and
    cooled targets. Cooldowns relax (session-failed first, global last, and global
    before current-socket tries) so memory can never brick a single-engine fleet."""
    _prune_cooldowns()
    now = time.time()
    session_blocked = sorted(t for t, exp in (_SESSION_FAILURES.get(session_id or "") or {}).items() if exp > now)
    base = list(dict.fromkeys(list(tried) + session_blocked))
    global_extra = sorted(set(_TARGET_COOLDOWNS.keys()) - set(base))
    candidates = [base + [t for t in global_extra if t not in base], base]
    if not tried and session_blocked:
        candidates.append(list(tried))
    for ex in candidates:
        target, rec = _choose_dictation(view, regions=regions, exclude=ex)
        if target:
            return target, rec
    return None, rec


def _stamp_region(headers: dict) -> None:
    """Tell the node which region the request entered from, for its request log: the first
    router's own region, kept when a second router forwards it."""
    if REGION:
        headers.setdefault("x-yakgrid-client-region", REGION)


def _upstream_headers_kwarg():
    import inspect
    import websockets
    params = inspect.signature(websockets.connect).parameters
    if "additional_headers" in params:
        return "additional_headers"
    if "extra_headers" in params:
        return "extra_headers"
    return None


def _upstream_ws_connect(url: str, query: str, unit: "str | None" = None,
                         request_id: "str | None" = None, client_region: "str | None" = None):
    import websockets
    headers = {}
    if request_id:
        headers["x-request-id"] = request_id
    if client_region:
        headers["x-yakgrid-client-region"] = client_region
    _stamp_region(headers)
    if SPEECH_ADMIT_WAIT_S:
        try:
            val = max(0.0, min(float(SPEECH_ADMIT_WAIT_S), 3600.0))
            headers["X-YakGrid-Wait-S"] = str(int(val) if val == int(val) else val)
        except ValueError:
            pass
    if unit:
        headers["X-YakGrid-Unit"] = unit
        pairs = [(k, v) for k, v in parse_qsl(query or "", keep_blank_values=True) if k != "unit"]
        pairs.append(("unit", unit))
        query = urlencode(pairs)
    kwargs = {"max_size": None}
    if headers:
        param = _upstream_headers_kwarg()
        if param:
            kwargs[param] = headers
    return websockets.connect(url + (f"?{query}" if query else ""), **kwargs)


async def _write_speech_frame(up, frame, unit: "str | None" = None) -> bool:
    """Whether to take another client frame for this provider.

    A closed WebSocket can still have a refusal, partial or final waiting
    to be read. Stop writing and let the normal receive loop process those
    frames and the close in order. Do not start a competing reader.
    """
    from websockets.exceptions import ConnectionClosed

    payload = frame["bytes"] if frame.get("bytes") is not None else frame["text"]
    if unit and frame.get("text") is not None:
        try:
            data = json.loads(frame["text"])
            if isinstance(data, dict) and data.get("type") in ("start", "resume"):
                payload = json.dumps({**data, "unit": unit})
        except Exception:
            pass
    try:
        await up.send(payload)
    except ConnectionClosed:
        return False
    return True


def _has_stop_frame(messages) -> bool:
    for m in messages:
        if m.get("text") is not None:
            try:
                if json.loads(m["text"]).get("type") == "stop":
                    return True
            except Exception:
                pass
    return False
_CONTROL = ("started", "resumed", "warming")


# What a client may see of a node's frame, per type: the ASR wire protocol's own fields and
# nothing else, so an extra field (an engine/host/model/device name a node adds, now or later)
# never reaches a phone. Error frames are not listed: they are rebuilt in the fixed vocabulary.
_WS_CLIENT_FIELDS = {
    "started": ("type", "protocol", "sessionId", "ackSeq", "control"),
    "resumed": ("type", "protocol", "sessionId", "ackSeq", "control"),
    "warming": ("type", "protocol", "sessionId", "elapsedMs", "expectedMs"),
    "ack": ("type", "protocol", "sessionId", "ackSeq"),
    "partial": ("type", "sessionId", "partial", "text", "delta"),
    "final": ("type", "sessionId", "stopId", "text", "recognizedThroughSeq"),
    "done": ("type", "sessionId", "stopId"),
    "stopExpired": ("type", "sessionId", "stopId", "reason"),
}


def _client_frame(msg):
    """(type, scrubbed text) for a node frame; scrubbed is None when the frame must not reach the
    client (binary, not JSON, an unknown type). A frame with an `error` and no type (a node's
    bare exception text) is an error frame."""
    if isinstance(msg, bytes):
        return None, None
    try:
        d = json.loads(msg)
    except Exception:
        return None, None
    if not isinstance(d, dict):
        return None, None
    typ = d.get("type")
    if typ is None and "error" in d:
        return "error", None
    keep = _WS_CLIENT_FIELDS.get(typ)
    if keep is None:
        return typ, None
    return typ, json.dumps({k: d[k] for k in keep if k in d})


def _target_cold(view: dict, target: str, unit_kind: "str | None" = None) -> bool:
    """True when the fleet view says the speech node at `target` holds its serving
    ASR unit non-resident, i.e. a session placed there pays a model load. `unit_kind`
    restricts the check to the selected unit (e.g. `asr_first_speaker` on a co-unit
    node whose ordinary `asr` is already warm). Unknown is not cold."""
    for host in (view.get("hosts") or {}).values():
        for node in host.get("nodes") or []:
            peer = str(node.get("peer") or "")
            if (peer[: -len("/livestack")] if peer.endswith("/livestack") else peer).rstrip("/") != target.rstrip("/"):
                continue
            if unit_kind:
                asr = [u for u in node.get("units") or [] if isinstance(u, dict) and u.get("kind") == unit_kind]
            else:
                asr = [u for u in node.get("units") or [] if isinstance(u, dict) and u.get("kind") in ("asr", "asr_first_speaker")]
            return bool(asr) and not any(u.get("resident") for u in asr)
    return False


def _same_device_targets(view: dict, target: str) -> "set[str]":
    """Base URLs of every target on the same physical `device_id` as `target`
    (including `target` itself). A facade node per port on one card shares its
    admission queue and exclusive-lease fence: refusing for the device on one
    port says nothing good about another port on the same card."""
    t = target.rstrip("/")
    out = {t}

    def base(node):
        p = str(node.get("peer") or "")
        return (p[:-len("/livestack")] if p.endswith("/livestack") else p).rstrip("/")

    did = None
    for host in (view.get("hosts") or {}).values():
        for node in host.get("nodes") or []:
            if base(node) == t:
                did = node.get("device_id")
                break
    if not did:
        return out
    for host in (view.get("hosts") or {}).values():
        for node in host.get("nodes") or []:
            if str(node.get("device_id") or "") == str(did) and base(node):
                out.add(base(node))
    return out


def _is_device_admission_refusal(reason: str) -> bool:
    r = (reason or "").lower()
    return any(w in r for w in ("did not grant", "device_busy", "held exclusively", "device held"))


def _target_cold_load_ms(view: dict, target: str, unit_kind: "str | None" = None) -> "int | None":
    """Measured cold-load estimate (ms) for a speech target's ASR unit kind from
    fleet `load.cold_start_s` telemetry, or None when unmeasured. A hint for
    `expectedMs` on a router `warming` frame, never a deadline."""
    for host in (view.get("hosts") or {}).values():
        for node in host.get("nodes") or []:
            peer = str(node.get("peer") or "")
            if (peer[: -len("/livestack")] if peer.endswith("/livestack") else peer).rstrip("/") != target.rstrip("/"):
                continue
            kinds = sorted({u.get("kind") for u in (node.get("units") or [])
                            if isinstance(u, dict) and u.get("kind") in ("asr", "asr_first_speaker")})
            if unit_kind:
                kinds = [k for k in kinds if k == unit_kind]
            measured = (node.get("load") or {}).get("cold_start_s") or {}
            for kind in kinds:
                sample = measured.get(kind) or {}
                val = sample.get("value") if isinstance(sample, dict) else None
                if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
                    return int(max(1000, min(val * 1000, 120000)))
            return None
    return None


def _warming_frame(session_id, t0: float, expected_ms=None) -> dict:
    """The router's own `warming` frame: the same shape a node sends (see
    _WS_CLIENT_FIELDS), sent as soon as the router knows the session may wait for
    a model load -- the chosen provider ranks cold, or a first provider refused and
    the session was re-placed. `elapsedMs` counts from the client's `start`."""
    frame = {"type": "warming", "protocol": 1}
    if isinstance(session_id, str) and session_id:
        frame["sessionId"] = session_id[:128]
    frame["elapsedMs"] = int((time.time() - t0) * 1000)
    if expected_ms:
        frame["expectedMs"] = int(expected_ms)
    return frame


def _session_id_of(first) -> "str | None":
    try:
        d = json.loads(first.get("text") or "")
        sid = d.get("sessionId") if isinstance(d, dict) else None
        return sid if isinstance(sid, str) else None
    except Exception:
        return None


@app.websocket(WS_PATH)
async def ws_transcribe(ws: WebSocket):
    import asyncio
    import websockets
    await ws.accept()
    t0 = time.time()
    ctx = {"t0": t0, "request_id": _request_id(ws.headers.get("x-request-id")),
           "owner_ns": owner_namespace(ws.headers.get("x-yakgrid-owner"))}
    inbox: asyncio.Queue = asyncio.Queue()

    async def client_reader():
        try:
            while True:
                m = await ws.receive()
                if m["type"] == "websocket.disconnect":
                    break
                inbox.put_nowait(m)
        except (WebSocketDisconnect, RuntimeError):
            pass
        inbox.put_nowait(None)

    reader = asyncio.create_task(client_reader())
    sent: list = []          # replayable client messages, in order (uncommitted only)
    replayable = True
    sent_bytes = 0
    committed = acked = False
    max_ack = -1             # highest ackSeq forwarded to the client
    got_partial = False      # at least one partial reached the client
    got_final = False        # a final/done reached the client: the session was served
    unproven_final = False   # v2 client will reject a non-empty final lacking coverage
    client_control = 1
    client_final_captured = None
    active_target = None
    outcome_recorded = False
    attempts: list = []
    tried: list = []
    t_first = t_partial = None
    pid = None
    reason = "no speech target"
    retry_after = 30
    up = None
    final_cause = None       # why this session ended unserved (ROUTE log only)
    warned = 0               # router-origin `warming` frames sent on this session
    owe_warming = None       # why a `warming` frame is owed once the client holds `started`
    last_client_warming_at = 0.0

    async def send_warming(why):
        """Router-origin `warming` for a placement that may wait for a load.
        The cause (`why`) stays in the journal; the client sees only the frame."""
        nonlocal warned, owe_warming, last_client_warming_at
        owe_warming = None
        warned += 1
        last_client_warming_at = time.time()
        fr.log_line(json.dumps({"event": "router_warming", "router_id": ROUTER_ID,
                          "request_id": ctx["request_id"], "why": why, "n": warned,
                          "after_ms": round((time.time() - t0) * 1000, 1)}))
        try:
            await ws.send_json(_warming_frame(_session_id_of(sent[0]) if sent else None, t0,
                                              expected_ms=_target_cold_load_ms(view, target, _dictation_unit())))
        except Exception:
            pass

    async def refuse(why, status=503):
        # The client gets the fixed vocabulary; `why` (engine ids, hosts, device
        # reasons) and the attempt list go to the log and the decision record.
        code = _vocab_code(status)
        _log_public_error(ctx["request_id"], "ws", status, code,
                          {"reason": why, "attempts": attempts})
        try:
            await ws.send_json({"type": "error", "error": code, "requestId": ctx["request_id"],
                                "retryAfterS": retry_after})
            await ws.close(code=1013, reason=code)
        except Exception:
            pass

    try:
        # The first client message must be start/resume: it is the request.
        first = await inbox.get()
        if first is None:
            return
        sent.append(first)
        session_id = _session_id_of(first)
        try:
            client_control = int((json.loads(first.get("text") or "{}") or {}).get("control") or 1)
        except Exception:
            client_control = 1
        regions, _src = _regions(ws, None)
        await _wait_for_initial_view()
        view = _view()
        max_attempts = SPEECH_ATTEMPTS if SPEECH_ATTEMPTS > 0 else None
        unit_sel = _dictation_unit()
        last_refusal_detail = ""
        n = 0
        while True:
            target, rec = _choose_speech_target(view, regions, session_id, tried)
            if pid is None:
                pid = rec["placement"]["problem_id"]
                max_attempts = max_attempts or rec["placement"]["attempt_policy"]["max_attempts"]
                ctx["fleet_route"] = rec
                rec["attempts"] = attempts
            if not target:
                reason = (f"{last_refusal_detail} | no further fresh target after {len(tried)} tried: "
                          f"{rec.get('reason')}" if attempts else f"no {DICTATION_KIND} target: {rec.get('reason')}")
                break
            n += 1
            tried.append(target)
            attempt_expect = rec.get("expect")
            attempt_is_cold = bool(attempt_expect == "cold" or _target_cold(view, target, unit_sel))
            # One operator-log line per placement: which engine serves this session.
            # Ids and counts only, no audio; lets "which engine heard this?" be a grep.
            top = (rec.get("targets") or [{}])[0]
            fr.log_line(json.dumps({"event": "router_engine_chosen", "router_id": ROUTER_ID,
                              "request_id": ctx["request_id"],
                              "session_id": _session_id_of(first),
                              "target": target, "engine_id": top.get("target_id"),
                              "host_id": top.get("host_id"), "attempt": n,
                              "fleet_url": ACTIVE_FLEET_URL,
                              "view_age_s": fr.view_age_s(ACTIVE_FLEET_URL),
                              "cold": attempt_is_cold}))
            # A cold provider, or a re-placement after a refusal, may hold the client
            # past its no-partial watchdog: say so at once and keep saying so while quiet.
            why_cold = ("re-placed after a refusal" if n > 1
                        else "ranked cold" if attempt_is_cold else None)
            if why_cold:
                await send_warming(why_cold)
            url = target.replace("http://", "ws://", 1).replace("https://", "wss://", 1) + WS_PATH
            q = ws.url.query
            refused = None
            active_target = target
            try:
                up = await asyncio.wait_for(_upstream_ws_connect(
                    url, q, unit_sel or None, request_id=ctx["request_id"],
                    client_region=ws.headers.get("x-yakgrid-client-region")), 5)
                for m in sent:
                    if not await (_write_speech_frame(up, m, unit_sel) if unit_sel
                                  else _write_speech_frame(up, m)):
                        t_client = None
                        break
                else:
                    t_client = asyncio.create_task(inbox.get())
                t_up = asyncio.create_task(up.recv())
                attempt_t0 = time.time()
                last_signal_at = time.time()
                last_warming_at = 0.0
                last_started_at = 0.0
                max_decoded = -1
                audio_frames_up = sum(1 for m in sent if m.get("bytes") is not None)
                stop_sent_at = time.time() if _has_stop_frame(sent) else None
                while refused is None:
                    waiting = {t_up} if t_client is None else {t_client, t_up}
                    done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED, timeout=0.1)
                    if t_client in done:
                        m = t_client.result()
                        if m is None:
                            t_up.cancel()
                            return
                        if not committed:
                            size = len(m.get("bytes") or b"") + len(m.get("text") or "")
                            sent_bytes += size
                            if sent_bytes > WS_REPLAY_MAX_BYTES:
                                replayable = False      # cannot replay: from here the session is final
                                committed = True
                                sent.clear()
                            else:
                                sent.append(m)
                        if m.get("bytes") is not None:
                            audio_frames_up += 1
                        elif m.get("text") is not None and stop_sent_at is None:
                            try:
                                dm = json.loads(m["text"])
                                if dm.get("type") == "stop":
                                    stop_sent_at = time.time()
                                    fcs = dm.get("finalCapturedSeq")
                                    if isinstance(fcs, (int, float)):
                                        client_final_captured = int(fcs)
                            except Exception:
                                pass
                        writing = await (_write_speech_frame(up, m, unit_sel) if unit_sel
                                         else _write_speech_frame(up, m))
                        t_client = asyncio.create_task(inbox.get()) if writing else None
                    if t_up in done:
                        try:
                            msg = t_up.result()
                        except websockets.ConnectionClosed as e:
                            if committed and got_final:
                                # The session already delivered its final: whatever close
                                # follows (a facade's 1013 when its worker hangs up after
                                # `done`) ends a served session, not a refused one. Logged as
                                # refused before 2026-12-04, which hid successes in the ledger.
                                try:
                                    await ws.close(code=1000)
                                except Exception:
                                    pass
                                if t_client is not None:
                                    t_client.cancel()
                                return
                            if committed:
                                report_target_failure(target, session_id)
                                up_code = e.rcvd.code if e.rcvd else 1011
                                if up_code not in (1000, 1001):
                                    _log_public_error(ctx["request_id"], "ws", 503, "unavailable",
                                                      f"upstream closed {up_code}: {(e.rcvd.reason if e.rcvd else '')[:100]}")
                                try:
                                    # normal closes pass; anything else is generic
                                    await ws.close(code=up_code if up_code in (1000, 1001) else 1011,
                                                   reason="" if up_code in (1000, 1001) else "unavailable")
                                except Exception:
                                    pass
                                final_cause = "upstream_closed_after_commit"
                                placement.record_outcome(pid, target=target, success=False, cause="upstream_closed_after_commit",
                                                         first_byte_ms=t_first, first_partial_ms=t_partial, attempts=attempts)
                                outcome_recorded = True
                                if t_client is not None:
                                    t_client.cancel()
                                return
                            refused = f"closed {e.rcvd.code if e.rcvd else '?'}: {(e.rcvd.reason if e.rcvd else '') or 'before admission'}"
                            break
                        if t_first is None:
                            t_first = round((time.time() - t0) * 1000, 1)
                        typ, clean = _client_frame(msg)
                        now_u = time.time()
                        if typ == "partial":
                            got_partial = True
                            last_signal_at = now_u
                        elif typ == "warming":
                            last_warming_at = now_u
                        elif typ in ("started", "resumed"):
                            last_started_at = now_u
                        if not committed and typ == "error":
                            try:
                                refused = json.loads(msg).get("error") or "error"
                            except Exception:
                                refused = "error"
                            break
                        if committed and typ == "error":
                            # a node's own error frame after admission: same vocabulary
                            _log_public_error(ctx["request_id"], "ws", 503, "unavailable", msg)
                            await ws.send_json({"type": "error", "error": "unavailable",
                                                "requestId": ctx["request_id"], "retryAfterS": retry_after})
                        elif clean is None:
                            # not part of the client protocol: never forwarded, never commits
                            _log_public_error(ctx["request_id"], "ws", 503, "unavailable",
                                              f"dropped node frame type={typ!r}")
                        elif not committed and typ in _CONTROL:
                            last_signal_at = now_u
                            if typ == "warming" or not acked:
                                await ws.send_text(clean)
                            acked = acked or typ in ("started", "resumed")
                            if owe_warming and acked:
                                await send_warming(owe_warming)
                        elif typ == "ack":
                            # An ack is NOT admission: a process-node facade acks audio into
                            # its resume cache while it is still asking for a device, and may
                            # then refuse (1013). Committing here ended such sessions as
                            # `upstream_closed_after_commit` instead of re-placing them (cn,
                            # 2026-12-03: the phone saw "no engine reachable"). The replay
                            # buffer still holds the audio, so forward the ack (the client's
                            # window must move) but only ever forward a higher one, so acks
                            # stay monotonic when a re-placed node acks the replay again.
                            try:
                                d_ack = json.loads(msg)
                                seq = int(d_ack.get("ackSeq"))
                            except Exception:
                                seq, d_ack = None, {}
                            ds = d_ack.get("decodedSeq") if isinstance(d_ack, dict) else None
                            if isinstance(ds, (int, float)) and ds > max_decoded:
                                max_decoded = int(ds)
                                last_signal_at = now_u
                            if seq is not None and seq > max_ack:
                                max_ack = seq
                                await ws.send_text(clean)
                        else:
                            if not committed:
                                committed = True        # a partial/final means the node admitted and is working
                                sent.clear()
                            if typ == "final" and client_control >= 2:
                                try:
                                    fd = json.loads(clean) or {}
                                except Exception:
                                    fd = {}
                                rts = fd.get("recognizedThroughSeq")
                                txt_f = fd.get("text") or ""
                                if txt_f and (rts is None or (client_final_captured is not None
                                                             and isinstance(rts, (int, float))
                                                             and rts < client_final_captured)):
                                    unproven_final = True
                            got_final = got_final or typ in ("final", "done")
                            if t_partial is None and typ == "partial":
                                t_partial = round((time.time() - t0) * 1000, 1)
                            await ws.send_text(clean)
                        t_up = asyncio.create_task(up.recv())
                    if refused is None and not got_final:
                        now_u = time.time()
                        if (not committed and not got_partial and (n > 1 or attempt_is_cold)
                                and now_u - last_client_warming_at >= 3.0):
                            await send_warming("still warming")
                        warming_active = bool(last_warming_at and now_u - last_warming_at < 2.5)
                        stop_budget = (SPEECH_STOP_FINAL_TIMEOUT_S if got_partial
                                       else min(SPEECH_STOP_FINAL_TIMEOUT_S, SPEECH_NO_PARTIAL_STOP_TIMEOUT_S))
                        # A warming heartbeat is progress, not post-stop silence: measure
                        # from the last heartbeat and never cut off an active load inside
                        # the cold ceiling. Once heartbeats cease, one full stop budget of
                        # silence applies from the last heartbeat.
                        stop_since = stop_sent_at
                        if stop_since is not None and not got_partial and last_warming_at:
                            stop_since = max(stop_since, last_warming_at)
                        warming_load_active = (warming_active and not got_partial
                                               and now_u - attempt_t0 <= SPEECH_COLD_ADMISSION_TIMEOUT_S)
                        if (stop_since is not None and now_u - stop_since > stop_budget
                                and not warming_load_active):
                            # A slow cold load is not an unhealthy target: only cool a
                            # target that stalled without ever reporting load progress.
                            if not last_warming_at:
                                report_target_failure(target, session_id)
                            if not committed and replayable and (max_attempts is None or n < max_attempts):
                                refused = "upstream_final_timeout"
                                break
                            final_cause = "upstream_final_timeout"
                            _log_public_error(ctx["request_id"], "ws", 503, "unavailable", "upstream_final_timeout")
                            placement.record_outcome(pid, target=target, success=False, cause=final_cause,
                                                     first_byte_ms=t_first, first_partial_ms=t_partial, attempts=attempts)
                            outcome_recorded = True
                            if t_client is not None:
                                t_client.cancel()
                            t_up.cancel()
                            try:
                                await ws.close(code=1011, reason="unavailable")
                            except Exception:
                                pass
                            return
                        if not got_partial:
                            cold_ceiling = now_u - attempt_t0 > SPEECH_COLD_ADMISSION_TIMEOUT_S
                            idle_budget = (SPEECH_PRE_COLD_PARTIAL_TIMEOUT_S if attempt_is_cold
                                           else SPEECH_PRE_PARTIAL_TIMEOUT_S)
                            idle_stall = (audio_frames_up > 0
                                          and now_u - last_signal_at > idle_budget)
                            no_partial_cap = (audio_frames_up > 0 and not attempt_is_cold and not warming_active
                                              and now_u - (last_started_at or attempt_t0) > SPEECH_NO_PARTIAL_MAX_S)
                            if cold_ceiling or idle_stall or no_partial_cap:
                                stall_cause = ("upstream_cold_admission_timeout" if cold_ceiling
                                               else "upstream_no_partial_cap" if no_partial_cap
                                               else "upstream_partial_stall")
                                recent_cold_warming = bool(attempt_is_cold and last_warming_at
                                                          and now_u - last_warming_at < 3.0)
                                if cold_ceiling or not recent_cold_warming:
                                    report_target_failure(target, session_id)
                                refused = stall_cause
                                break
                if t_client is not None:
                    t_client.cancel()
                t_up.cancel()
            except WebSocketDisconnect:
                return
            except Exception as e:  # noqa: BLE001 - connect failure etc: a refusal, not a crash
                refused = f"{type(e).__name__}: {e or '(no message)'}"
            if up is not None:
                try:
                    await asyncio.wait_for(up.close(), timeout=1.5)
                except Exception:
                    pass
                up = None
            attempts.append({"target": target, "expect": attempt_expect,
                             "attempt_is_cold": attempt_is_cold,
                             "result": f"refused: {str(refused)[:160]}"})
            reason = str(refused)
            last_refusal_detail = f"refused: {reason}"
            if any(w in reason.lower() for w in ("did not grant", "busy", "held")):
                fr.mark_busy(ACTIVE_FLEET_URL, target)
                view = _view()
            if _is_device_admission_refusal(reason):
                # Spend the next attempt on another card, not another port of the
                # same card's admission queue (zz-dragon:8766 -> :8767 while an
                # exclusive lease fenced the whole device, 2026-12-30).
                for sibling in sorted(_same_device_targets(view, target) - set(tried)):
                    tried.append(sibling)
            if committed and not replayable:
                break
            if n >= max_attempts:
                break
        final_cause = reason
        await refuse(reason)
        placement.record_outcome(pid, target=None, success=False, cause=reason[:200], attempts=attempts,
                                 final_ms=round((time.time() - t0) * 1000, 1))
    except HTTPException as e:
        final_cause = str(e.detail)
        await refuse(str(e.detail), e.status_code)
    finally:
        # One ROUTE row per session, keyed by the request id the client was handed.
        # `ok` requires an actual final delivered to the client: a partial followed
        # by client abandonment or upstream failure is never a served session and
        # never feeds `success=True` into placement learning.
        row_cause = final_cause or ("unproven_final" if unproven_final else None)
        if got_final and not final_cause and not unproven_final:
            _outcome, _status = "ok", 101
        elif final_cause and not got_partial:
            _outcome, _status = "refused", 503
        else:
            _outcome, _status = "abandoned", (503 if row_cause else 101)
        ROUTES.record(**fr.route_row(ctx, ROUTER_ID, _outcome, _status, cause=row_cause))
        if unproven_final and pid and not outcome_recorded:
            placement.record_outcome(pid, target=active_target, success=False, cause="unproven_final",
                                     first_byte_ms=t_first, first_partial_ms=t_partial, attempts=attempts)
        if (got_final and not final_cause and not unproven_final and not outcome_recorded and pid
                and not any(a["result"] == "ok" for a in attempts)):
            placement.record_outcome(pid, target=active_target, success=True,
                                     first_byte_ms=t_first, first_partial_ms=t_partial,
                                     final_ms=round((time.time() - t0) * 1000, 1), attempts=attempts)
        reader.cancel()
        if up is not None:
            try:
                await asyncio.wait_for(up.close(), timeout=1.5)
            except Exception:
                pass


def bind_hosts(value: str) -> list[str]:
    """`YAKGRID_ROUTER_HOST` is one address or a comma list (loopback for a same-host relay plus
    the tailnet address for a relay on another host). Name each address: a wildcard would also
    answer on a public interface, and the router holds no credential."""
    hosts = list(dict.fromkeys(h.strip() for h in value.split(",") if h.strip()))
    if not hosts:
        raise ValueError("YAKGRID_ROUTER_HOST names no address")
    return hosts


def bind_sockets(hosts: list[str], port: int) -> list[socket.socket]:
    socks = []
    try:
        for host in hosts:
            s = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
            socks.append(s)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((host, port))
    except Exception:
        for s in socks:
            s.close()
        raise
    return socks


# How long a stopping router waits for open connections before it closes them. Unbounded,
# uvicorn waits for every keep-alive client to hang up: zz-tower2's router sat in
# "Waiting for connections to close" refusing new work for minutes after a restart on
# 2026-12-04 (17:00 CST) and cut histo's v28 run. The unit's TimeoutStopSec sits just above.
GRACEFUL_S = float(os.environ.get("YAKGRID_ROUTER_GRACEFUL_S", "15"))


def server_config(host=None):
    import uvicorn
    return uvicorn.Config(app, host=host or "127.0.0.1", port=PORT, server_header=False,
                          timeout_graceful_shutdown=GRACEFUL_S)


if __name__ == "__main__":
    import uvicorn
    fr.log_line(f"[yakgrid-router] {ROUTER_ID} rev={REVISION} region={REGION or '-'} "
          f"fleet={FLEET_URL or '(unset)'} on {BIND_HOST}:{PORT}")
    _hosts = bind_hosts(BIND_HOST)
    _archive = requester_listener.managed(_hosts, PUBLIC_ALL, REVISION)
    if _archive:
        requester_listener.run(uvicorn.Server(server_config(_hosts[0])), _archive, REVISION,
                               lambda: bind_sockets(_hosts, PORT)[0])
    elif len(_hosts) == 1:
        uvicorn.Server(server_config(_hosts[0])).run()
    else:
        uvicorn.Server(server_config()).run(sockets=bind_sockets(_hosts, PORT))
