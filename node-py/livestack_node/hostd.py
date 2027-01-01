"""hostd.py — the YakGrid broker: a minimal host-broker HTTP daemon.

YakGrid is Livestack's GPU-residency arbitration layer — priority-preemptive,
lease-based — that lets live (ASR/TTS), interactive (chipgen), and batch
(meeting-digest) workloads share one host's GPU in yakgrid instead of fighting.

Wraps a HostBroker + RestPeers for the model-server nodes sharing one host's GPU
and exposes the planner over HTTP so any consumer can ask for admission before it
loads a heavy unit:

    POST /admit  {"kind": "align"}   -> {"granted": true, "device_id": "...", "plan": "..."}
    GET  /status                      -> per-node residence snapshot
    GET  /plan                        -> dry-run desired plan (no dispatch)
    GET  /fleet                       -> the whole-fleet view (see fleet_view())

The same process runs as a FLEET BROKER with ``LIVESTACK_DISPATCH=observe``:
peers on every host, plans over all of them, and dispatches nothing. That is the
safety property — one card, one master — and it is proven by absence: no
``[hostbroker] evict``/``warm`` line may appear in a fleet broker's journal while
the host brokers' own journals keep showing theirs. See
``_plans/fleet-broker.md``.

Run:  python -m livestack_node.hostd
Config via env:
    LIVESTACK_PEERS      comma-separated /livestack base URLs
                         (default: polyasr 8766, polytts 8100, chipgen 8844 on localhost;
                         "none" = explicitly peerless, e.g. the build broker)
    LIVESTACK_HOST_ID    default node-d
    LIVESTACK_VRAM_GB    device capacity (default 24)
    LIVESTACK_RESERVED_GB activation/driver slack the planner never allocates (default 2)
    LIVESTACK_BROKER_PORT default 8799
    LIVESTACK_DEVICES    hosted devices, e.g. {"buildhost-a": {"hosted": true,
                         "concurrency": 1, "labels": {"arch": "linux/amd64"}}}
                         A held device is reserved for a human and never planned on:
                         {"host-a/gpu0": {"hold": "histo training"}}
    LIVESTACK_UNITS      kinds no peer reports, e.g. {"build": {"priority": 20}}
    LIVESTACK_DEVICE_METERS JSON device ID -> logical CUDA index for local devices
                         without a model facade; supplies lease memory measurements.
                         Checked against the driver at start (gpu_identity.py)
    LIVESTACK_PROBES     health probes for hosted devices:
                         {"buildhost-a": {"cmd": "docker info", "interval_s": 60}}
    LIVESTACK_LEASE_TTL_S hosted-lease expiry without heartbeats (default 120)
    LIVESTACK_FLEET_TOKENS_FILE  mode-0600 JSON file of bearer token ->
                         principal, read FIRST (the file wins over the inline
                         env; a world-readable file is REFUSED — see
                         fleet_auth.principals_from_env). When principals
                         exist, POST /admit and POST /fleet/admit REQUIRE a
                         token and the owner comes from it, never the body:
                           {"<tok>": {"name":"media-corpus","owner":"media-corpus"},
                            "<tok>": {"name":"hub","delegate_prefix":"acct_"}}
                         `"delegate_prefix": "*"` is the ONE prefix that means
                         every owner: the engine case, where the caller asserts
                         the owner and the engine only relays it. An empty or
                         absent prefix is refused, so that principal cannot be
                         minted by a typo.
                         A fixed principal is one service with one identity; a
                         delegating one has authenticated somebody else and may
                         name an owner inside its prefix. Unset = no auth,
                         which makes any quota advisory — the startup line and
                         GET /fleet both say so. Quote the inline form for
                         systemd (bare double quotes are stripped).
    LIVESTACK_FLEET_TOKENS  inline fallback of the same JSON, used only when
                         the file variable is unset. Prefer the file: the one
                         secret in the system should not be inline JSON.
    LIVESTACK_NODE_CONTROL_TOKEN_FILE mode-0600 file containing the bearer token
                         hostd sends when it warms, evicts, or reclaims a node.
                         Reads remain unauthenticated. Required when nodes set
                         LIVESTACK_NODE_TOKENS_FILE.
    LIVESTACK_ACCOUNT_QUOTA  max concurrent fleet slots ONE account may hold.
                         UNSET = no ceiling, which is the right default for a
                         single-operator fleet and the WRONG one the day
                         strangers can register. A refused admit is a 429 naming
                         the count, never a silent demotion.
                         Worth only as much as `owner` is: it is a string the
                         caller supplies, so fronting public registration means
                         the owner must arrive from an authenticated channel.
    LIVESTACK_ACCOUNT_QUOTAS  per-account overrides, e.g. {"media-corpus": 8}
    LIVESTACK_FAIR_SHARE_PENALTY_S  seconds of urgency an account forfeits per
                         slot it already holds, applied to the deadline ordering
                         (default 30; 0 disables). A no-op on a single-tenant
                         fleet, where every job carries the same owner.
    LIVESTACK_DISPATCH   "apply" (default) = a host broker, warms and evicts its
                         own host's units. "observe" = a FLEET broker: same
                         planning, same /fleet view, dispatches NOTHING.
    LIVESTACK_BROKER_URL (read by NODES, not by the broker) comma-separated
                         brokers a node reports for duty to — its host broker and,
                         with a fleet broker deployed, that too. Announcing to
                         both is what lets LIVESTACK_PEERS shrink back to meaning
                         "the operator says this ought to exist".
    LIVESTACK_LINK_PEERS comma-separated OTHER host brokers' base URLs. Each is
                         timed on the reconcile loop and its own `links` row is
                         collected, so the fleet holds a measured MATRIX rather
                         than one broker's star. Unmeasured pairs have no opinion.
    LIVESTACK_FLEET_BROKERS_FILE  one fleet list of `host_id=url` lines, the same on every
                         host (default /etc/livestack/fleet-brokers), joined to
                         LIVESTACK_LINK_PEERS; re-read when it changes; own line skipped.
    LIVESTACK_RELAYS     JSON of relay vantage points the fleet cannot measure
                         itself: {"<id>": {"region": "na", "links": {"<host>":
                         <ms>}}}. A caller with no links row ranks from
                         `vantage=relay:<id>`; declared links are carried into
                         the fleet view as `relays`.
    LIVESTACK_CAPABILITY_TTL  seconds a node's /capability descriptor is cached
                         for the /fleet view (default 15). /fleet is a poll
                         surface and probes to Nanjing cost 0.5-1.5s each.
    LIVESTACK_LEDGER     "0" disables decision-ledger emission entirely
    LIVESTACK_LEDGER_DIR where ledgers are written (default ~/.cache/livestack)
    LIVESTACK_LEDGER_MAX_MB / _FILES / _AGE_DAYS   the bound. AGE_DAYS is unset
                         by default and unset means the age window is DISABLED —
                         a delete-shaped bound must never default to deleting.
"""
from __future__ import annotations

import json
import uuid
import urllib.parse
from pathlib import Path
import os
import sys
import time
from dataclasses import replace
from typing import Any, Dict, List, Optional

from .hostbroker import HostBroker, LocalDeviceMeterPeer, RestPeer
from .device_leases import DeviceLeaseStore
try:
    # Module level, because endpoint annotations resolve against module globals
    # (`from __future__ import annotations`); FastAPI itself stays a lazy import.
    from starlette.requests import Request as HTTPRequest
except ImportError:
    HTTPRequest = None
from .mesh_peer import MeshPeer, RelayRoute, facade_id
from . import meshlink_runtime, relay_control
from .membership import MembershipPolicy, RosterFull, policy_from_env
from .fleet_scheduler import SchedulerPolicy
from .planner import (DEFAULT_DEVICE_RESERVE_BYTES, Defer, Device, Request, Residency,
                      Unit, Evict, Grant, Load, Yield, plan as _plan)

GB = 1_000_000_000
DEFAULT_RESERVED_GB = DEFAULT_DEVICE_RESERVE_BYTES / GB

# `wait_s` on POST /admit: the longest a caller may ask to be held, and how often
# a held request is planned again.
ADMIT_WAIT_MAX_S = 3600.0
ADMIT_WAIT_POLL_S = 1.0


class AdmitQueue:
    """Arrival order among held /admit requests with the same requirement.

    Only the head of a requirement's line plans; the rest wait their turn, so a
    later arrival cannot take room an earlier one is waiting for. A request
    leaves the line when it is answered or its caller gives up, whichever
    comes first.
    """

    def __init__(self):
        import threading
        self._lock = threading.Lock()
        self._lines: Dict[str, List[str]] = {}

    def waiting(self, key, req_id):
        from contextlib import contextmanager

        @contextmanager
        def hold():
            with self._lock:
                self._lines.setdefault(key, []).append(req_id)
            try:
                yield
            finally:
                with self._lock:
                    line = self._lines.get(key, [])
                    if req_id in line:
                        line.remove(req_id)
                    if not line:
                        self._lines.pop(key, None)
        return hold()

    def is_head(self, key, req_id):
        with self._lock:
            line = self._lines.get(key)
            return bool(line) and line[0] == req_id


# Priority policy (lower = more important). The ASR pipeline (asr/align/diarize)
# outranks TTS, which outranks chipgen — so a digest'''s align can preempt idle
# TTS/chipgen. Decoupled from the residency tier on purpose: align/diarize are
# demand-driven (UNPINNED residence) yet high priority.
DEFAULT_PRIORITIES = {"asr": 10, "align": 15, "diarize": 15,
                      "qwen": 20, "voxcpm": 20, "chipgen": 30}

# Measured 2026-06-28 on node-d (real per-process VRAM occupancy in bytes,
# incl. the cached activation workspace torch holds after a forward pass — which
# is what actually fills the card). diarize runs on CPU (~50 MiB GPU) -> 0.5 GB floor.
DEFAULT_FOOTPRINTS = {"asr": 5_070_913_536, "align": 5_295_308_800,
                      "diarize": 524_288_000, "voxcpm": 6_543_114_240,
                      "qwen": 9_393_143_808, "chipgen": 5_259_657_216}


def make_peer(url, *, priorities=None, fallback_footprints=None,
              control_token=None, relay_config=None, relay_account=None,
              relay_device=None) -> RestPeer:
    """Scheme-selecting Peer factory: the one place a roster URL is turned into
    a dialer. `http(s)://` → RestPeer (unchanged); `mesh://` → MeshPeer over
    the meshlink relay stack. Anything else is refused by name — an unmapped
    scheme must not fall through to urllib and fail there as "unknown url
    type", forty minutes later, in a different process."""
    if url.startswith(("http://", "https://")):
        return RestPeer(url, priorities=priorities,
                        fallback_footprints=fallback_footprints,
                        control_token=control_token)
    if url.startswith("mesh://"):
        import socket
        cfg = relay_config
        if cfg is None:
            cfg = relay_control.RelayConfig.from_env()
        relays = [RelayRoute(url=u, relay_id=rid) for u, rid in
                  _relay_ids_for(cfg.urls).items()]
        return MeshPeer(url, relays=relays, relay_config=cfg,
                        account_id=relay_account or "livestack-broker",
                        device_id=relay_device or socket.gethostname(),
                        priorities=priorities,
                        fallback_footprints=fallback_footprints,
                        control_token=control_token)
    raise ValueError(f"unsupported peer URL scheme in {url!r} "
                     "(expected http(s):// or mesh://)")


def _relay_ids_for(urls) -> Dict[str, str]:
    """Relay URL → relay_id for capability minting.

    The parser lives in relay_control (next to the minting both sides mint
    against); hostd keeps this name so its call sites and its historical
    unprefixed skip lines stay unchanged."""
    return relay_control.relay_ids_from_env(
        urls, log=lambda m: print(m, flush=True))


def build_broker(peer_urls: List[str], device_config=None,
                 default_vram_gb: float = 24.0, default_reserved_gb: float = DEFAULT_RESERVED_GB,
                 membership=None, extra_units=None, dispatch: bool = True,
                 ledger=None, emitter_id: str = "host-broker",
                 node_control_token: Optional[str] = None,
                 device_meters=None) -> HostBroker:
    """Federated by default: devices are DISCOVERED from the peers (one per reported
    device_id, across however many hosts), sized from device_config[device_id] or the
    default. Point peer_urls at nodes on several hosts and the same broker plans and
    dispatches across all their GPUs. extra_units declares kinds no peer will ever
    report (the peerless case: a BUILD host whose "build" unit lives only in config).

    Peer URLs keep their scheme: http(s) facade URLs become RestPeers, mesh://
    URLs become MeshPeers — to planning and membership both remain opaque
    URL-keyed records."""
    peers = [make_peer(u, priorities=DEFAULT_PRIORITIES,
                       fallback_footprints=DEFAULT_FOOTPRINTS,
                       control_token=node_control_token)
             for u in peer_urls]
    if not isinstance(device_meters or {}, dict):
        raise ValueError("device_meters must map device IDs to logical CUDA indices")
    peers.extend(LocalDeviceMeterPeer(device_id.rsplit("/", 1)[0], device_id, index)
                 for device_id, index in (device_meters or {}).items())
    return HostBroker(devices=None, peers=peers, device_config=device_config or {},
                      default_capacity={"vram_bytes": int(default_vram_gb * GB),
                                        "reserved": int(default_reserved_gb * GB)},
                      clock=time.monotonic, log=lambda m: print(m, flush=True),
                      membership=membership, extra_units=extra_units,
                      dispatch=dispatch, ledger=ledger,
                      emitter="host-broker" if dispatch else "fleet-broker",
                      emitter_id=emitter_id)


def _http_json(url: str, timeout: float = 5.0) -> dict:
    import urllib.request
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _delete_json(url: str, timeout: float = 30.0) -> dict:
    import urllib.request
    req = urllib.request.Request(url, method="DELETE")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


def _post_json(url: str, body: dict, timeout: float = 30.0) -> dict:
    import urllib.request
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


# Fleet placement (increment 4) acts only when this is "on": until the dry-run record has
# been checked, a fleet placement request is refused and the ranking is only reported.
FLEET_PLACEMENT = os.environ.get("LIVESTACK_FLEET_PLACEMENT", "dry-run").strip().lower()
# Weight fetch (increment 5) serves and fetches only when this is "on"; nothing fetches on
# its own even then (a fetch is asked for by hand).
KEEP_WEIGHTS_EVERY_S = float(os.environ.get("LIVESTACK_KEEP_WEIGHTS_EVERY_S", "600"))
STAGE_HUB = Path(os.environ.get("LIVESTACK_WEIGHT_STAGE_HUB") or os.path.expanduser("~/.cache/livestack/stage-hub"))
WEIGHT_FETCH = os.environ.get("LIVESTACK_WEIGHT_FETCH", "off").strip().lower()
# Free disk a fetch must leave on the cache's filesystem.
WEIGHT_FETCH_MIN_FREE = float(os.environ.get("LIVESTACK_WEIGHT_FETCH_MIN_FREE_GB", "20")) * 1e9
DRAIN_TRANSFER_GRACE_S = float(os.environ.get("LIVESTACK_DRAIN_TRANSFER_GRACE_S", "60"))


def build_app(broker: HostBroker):
    from fastapi import FastAPI, Body, Header, HTTPException
    from fastapi.responses import HTMLResponse, JSONResponse

    from .ui import page as ui_page
    from .observer_startup import StartupInventory
    startup_inventory = StartupInventory(observer=getattr(broker, "dispatch", None) is False)
    app = FastAPI(title="Livestack YakGrid broker")
    # One journal line per mutating request and per auth refusal, with source
    # address and principal name — the evidence the R.3 inventory gate reads
    # ("zero 401s from an address not in the inventory"). Reads stay silent;
    # see request_log.py for the reasoning and what is never logged.
    from . import request_log
    request_log.attach(
        app,
        principal_for=lambda headers: request_log.principal_label(
            headers.get("authorization"),
            getattr(broker, "fleet_principals", None)))
    state = {"last_evicted_at": {}, "started": time.monotonic()}

    def not_ready_yet(reason: Optional[str]) -> bool:
        """Is this refusal only the broker not having heard from its nodes yet? Within
        LIVESTACK_STARTUP_GRACE_S of a (re)start, "unknown kind" or "no unit satisfies"
        means a node has not registered or been probed, not that the unit does not exist:
        an intent seconds after a restart was refused "unknown kind" (zz-whitby 2026-12-02)."""
        grace = float(os.environ.get("LIVESTACK_STARTUP_GRACE_S", "45"))
        return bool(reason) and time.monotonic() - state["started"] < grace and (
            reason == "unknown kind" or reason.startswith("no unit satisfies"))

    def starting(reason: str) -> dict:
        left = max(1.0, float(os.environ.get("LIVESTACK_STARTUP_GRACE_S", "45"))
                   - (time.monotonic() - state["started"]))
        return {"granted": False, "not_ready": True, "retry_after_s": min(5.0, left),
                "reason": f"host broker starting: not yet heard from every node ({reason}); ask again"}
    if hasattr(broker, "use_exclusive_store"):
        ledger_dir = os.environ.get("LIVESTACK_LEDGER_DIR") or os.path.expanduser("~/.cache/livestack")
        os.makedirs(ledger_dir, exist_ok=True)
        broker.use_exclusive_store(DeviceLeaseStore(
            os.path.join(ledger_dir, "device-exclusivity.sqlite3")))
    # Hosted-backend health probes (LIVESTACK_PROBES), run on the reconcile
    # loop's cadence. probe_state is what /status reports under "hosted".
    import json as _json
    probes = _json.loads(os.environ.get("LIVESTACK_PROBES", "").strip() or "{}")
    probe_state: Dict[str, dict] = {}

    def _track(p):
        for ev in p.of(Evict):
            state["last_evicted_at"][ev.kind] = time.monotonic()

    def _read_principal(broker, authorization) -> Optional[str]:
        """The principal NAME a credential on a READ endpoint resolves to, or
        None. Reads stay open — no credential, unknown token, or auth not
        configured all mean "anonymous" and are recorded as such (null), never
        refused: the refusal machinery belongs to the write endpoints."""
        principals = getattr(broker, "fleet_principals", None)
        if not principals or not authorization:
            return None
        from .fleet_auth import AuthError, bearer_token, principal_for
        try:
            return principal_for(principals, bearer_token(authorization)).name
        except AuthError:
            return None

    admit_queue = AdmitQueue()

    # Adding a model: the runbook, the vocabulary and a fit/match check, as MCP
    # (POST /mcp) and plain HTTP. All reads over the fleet view; see fleet_mcp.py.
    from . import fleet_mcp
    fleet_mcp.mount(app, lambda: broker.fleet_view(), lease_peers=lambda: broker.link_peers)

    # ---- DRAIN (openspec yakgrid-fleet-units-measured-footprints-drain, capability
    # yakgrid-drain-restart, scope "broker"). A restart used to drop every admission
    # waiting inside this process: a Gettysburg FLUX painting's round 3 got "YakGrid
    # admission unavailable" on 2026-12-02. A drain fences NEW admissions (they are
    # refused with `retry_after_s`, and callers ask again within their budget), lets the
    # ones in progress finish, and reports `drained` when none is left; only then may
    # the caller restart this broker. A drain past its deadline is `timeout` and lifts
    # the fence: it never acts. Loads in flight survive the restart (the ledger adopts
    # them from node reports).
    import threading as _threading
    from . import drains as _drains
    drain_store = _drains.DrainStore()
    admissions = {"in_progress": 0, "inflight": {}}
    admissions_lock = _threading.Lock()
    from . import drain_actions as _drain_actions
    for closed in drain_store.recover():
        if closed.get("handoff") and getattr(broker, "reservations", None) is not None:
            # A broker that drained and restarted itself left its in-flight ledger here.
            n = _drain_actions.load_handoff(broker.reservations, closed["handoff"], time.monotonic())
            print(f"[yakgrid] drain {closed['drain_id']}: {n} ledger entries handed over", flush=True)
        _drains.notify("drain-ended", closed, closed["notified"] + closed["refused_owners"])
    drain_runner = _drain_actions.Runner()
    keeper = None       # standing restart requests (restarts.py); set below on a host broker
    drain_workers = {}

    def _local_addresses() -> set:
        import socket
        out = {"127.0.0.1", "localhost", "::1"}
        try:
            out |= {a[4][0] for a in socket.getaddrinfo(socket.gethostname(), None)}
        except OSError:
            pass
        try:
            import subprocess as _sp
            out |= set(_sp.run(["hostname", "-I"], capture_output=True, text=True,
                               timeout=5).stdout.split())
        except Exception:
            pass
        return out

    def _act(rec: dict) -> None:
        """Carry out a drained drain's action (drain_actions.py), off the request path."""
        def update(**kw):
            out = drain_store.update(rec["drain_id"], **kw)
            if kw.get("state") not in (None,) + _drains.OPEN:
                print(f"[yakgrid] drain {rec['drain_id']} {kw['state']}"
                      + (f": {kw.get('why')}" if kw.get("why") else ""), flush=True)
                _drains.notify("drain-ended", out, out["notified"] + out["refused_owners"])
            return out
        try:
            if rec["scope"] == "broker":
                handoff = (_drain_actions.ledger_handoff(broker.reservations)
                           if getattr(broker, "reservations", None) is not None else {})
                update(state="acting", handoff=handoff)
                # --no-block: systemd restarts this process after the call returns.
                done = drain_runner.systemctl(["--no-block", "restart", rec["service"]])
                if not _drain_actions.ordered(done):
                    update(state="failed", why=f"systemctl restart: {done.stderr.strip()[-300:]}")
                return
            drain_runner.run(rec, update)
        except Exception as e:
            update(state="failed", why=f"{type(e).__name__}: {e}")

    def _drive_drains() -> None:
        """Advance drains on their own: a drained drain with an action is carried out."""
        while True:
            time.sleep(float(os.environ.get("LIVESTACK_DRAIN_POLL_S", "1")))
            try:
                for rec in list(drain_store.records.values()):
                    if rec["state"] in ("fencing", "drained"):
                        rec = _drain_state(rec, check_nodes=True)
                    # A broker drain of a standing request is acted on by its keeper, behind the guard.
                    if (rec["state"] == "drained" and rec.get("action")
                            and rec["drain_id"] not in drain_workers):
                        t = _threading.Thread(target=_act, args=(dict(rec),), daemon=True,
                                              name=f"drain-{rec['drain_id']}")
                        drain_workers[rec["drain_id"]] = t
                        t.start()
            except Exception as e:
                print(f"[yakgrid] drain driver: {type(e).__name__}: {e}", flush=True)

    _threading.Thread(target=_drive_drains, daemon=True, name="drain-driver").start()

    def _in_scope(rec: dict) -> List[tuple]:
        """Admissions in progress inside a drain's scope, as (kind, owner)."""
        with admissions_lock:
            now = [a[:2] for a in admissions["inflight"].values()]
        return now if rec["scope"] == "broker" else [(k, o) for k, o in now if k in rec["kinds"]]

    def _admissions_at_work(everyone: bool = False) -> List[str]:
        """Admissions in progress, without those that only stand in a card's line: held back by a
        restart they cannot begin, and their place outlives it."""
        with admissions_lock:
            now = list(admissions["inflight"].values())
            unread = admissions["in_progress"] - len(now)      # their body is not read yet
        line = {} if everyone else getattr(broker, "_exclusive_arrived", {})
        rows = [f"admission of {a[0] or 'a card'} for {a[1] or 'unnamed owner'}" for a in now if a[2] not in line]
        return rows + ["an admission just arriving"] * max(0, unread)

    def _scope_nodes(rec: dict) -> List[str]:
        """The nodes a node or unit drain covers, by what they reported to this broker."""
        if rec["scope"] == "node":
            return [rec["target"]]
        if rec["scope"] == "unit":
            return sorted({str(key) for (k, key) in (getattr(broker, "peer_units", None) or {})
                           if k in rec["kinds"] and str(key).startswith("http")})
        return []

    def _drain_state(rec: dict, check_nodes: bool = False) -> dict:
        """A drain's state now. Its admissions are counted here; for a node or unit drain
        the nodes' own in-flight work is asked only by the drain driver (``check_nodes``),
        off the request path, and a drain is `drained` only when both are idle."""
        if rec["state"] == "fencing":
            # Outgoing weight transfers hold a broker drain only for a grace period: a
            # receiver resumes a cut transfer (HTTP Range), so a 4 GB fetch over a slow link
            # must not hold a restart for hours.
            sending = (transfers["n"] if time.time() - rec["started"] < DRAIN_TRANSFER_GRACE_S else 0)
            busy = (len(_admissions_at_work()) + sending if rec.get("restart_id") and rec["scope"] == "broker"
                    else admissions["in_progress"] + sending if rec["scope"] == "broker"
                    else len(_in_scope(rec)))
            node_busy = []
            if busy == 0 and rec["scope"] != "broker":
                if not check_nodes:
                    return {**rec, "in_progress": 0}
                node_busy = [f"{url}: {why}" for url in _scope_nodes(rec)
                             for why in _drain_actions.node_busy(url)]
                if node_busy != rec.get("node_busy"):
                    rec = drain_store.update(rec["drain_id"], node_busy=node_busy)
            if busy == 0 and not node_busy:
                rec = drain_store.update(rec["drain_id"], state="drained", node_busy=[])
            elif time.time() > rec["deadline"]:
                rec = drain_store.update(rec["drain_id"], state="timeout",
                                         blocked_by=[f"{k} for {o or 'unnamed owner'}"
                                                     for k, o in _in_scope(rec)]
                                         + list(rec.get("node_busy") or []))
                _drains.notify("drain-ended", rec, rec["notified"] + rec["refused_owners"])
        in_progress = (admissions["in_progress"] + transfers["n"] if rec["scope"] == "broker"
                       else len(_in_scope(rec)))
        return {**rec, "in_progress": in_progress,
                **({"transfers": transfers["n"]} if rec["scope"] == "broker" else {})}

    def _fenced(rec: dict, owner: Optional[str], kind: Optional[str] = None) -> JSONResponse:
        drain_store.note_refused(rec["drain_id"], owner)
        emit = getattr(broker, "_emit", None)
        if emit is not None and getattr(broker, "ledger", None) is not None:
            # A fenced admission is a deferral like any other, and says which drain held it.
            from .ledger import Decision
            emit(Decision(emitter=broker.emitter, emitter_id=broker.emitter_id, decision="defer", kind=kind,
                          candidates=[], chosen=None,
                          request={"kind": kind, "owner": owner, "drain_id": rec["drain_id"]},
                          reason=f"fenced by drain {rec['drain_id']} ({rec['scope']}"
                                 f"{' ' + rec['target'] if rec.get('target') else ''}: "
                                 f"{rec['reason'] or 'a restart'})"))
        return JSONResponse(_fence_answer(rec), headers={"Retry-After": "5"})

    def _fence_answer(rec: dict) -> dict:
        what = "host broker" if rec["scope"] == "broker" else f"{rec['scope']} {rec['target']}"
        return {"granted": False, "draining": True, "retry_after_s": 5,
                **({"draining_node": rec["target"]} if rec["scope"] == "node" else {}),
                "drain_id": rec["drain_id"],
                "reason": f"{what} draining for {rec['reason'] or 'a restart'} "
                          f"(drain {rec['drain_id']}); ask again"}

    def _held() -> Optional[dict]:
        if keeper is None:
            return None
        with broker.entry:
            return broker.gate()

    def _sent_away(hold: dict, payload: dict, owner: Optional[str], arrived: Optional[float] = None) -> dict:
        """A model load that comes while a restart holds new work back: every release asks again
        on `retry_after_s`, under the same request id, and gets its turn back."""
        kind, requires = payload.get("kind") or "", payload.get("requires") or {}
        broker.keep_place(payload["id"], owner, broker._devices_serving(kind, requires),
                          broker._now() if arrived is None else arrived, kind or json.dumps(requires, sort_keys=True))
        if hold.get("drain_id"):
            drain_store.note_refused(hold["drain_id"], owner)
        return dict(hold)

    # Weight files this broker is sending to another host are work in progress too: a broker
    # drain waits for them. 2026-12-03, a drain-restart of xc-tower-ubuntu cut zz-leaky's
    # 4.5 GB fetch at 2.1 GB (the receiver's sha256 check refused the partial file). Counted
    # in a raw ASGI wrapper, because a streamed file is still being sent after the handler
    # returns.
    transfers = {"n": 0}
    transfers_lock = _threading.Lock()

    class _CountTransfers:
        def __init__(self, inner):
            self.inner = inner

        async def __call__(self, scope, receive, send):
            path = scope.get("path", "") if scope.get("type") == "http" else ""
            if not path.startswith(("/yakgrid/weights/file", "/yakgrid/weights/path-file")):
                return await self.inner(scope, receive, send)
            with transfers_lock:
                transfers["n"] += 1
            done = {"v": False}

            async def counted(message):
                if (message.get("type") == "http.response.body" and not message.get("more_body")
                        and not done["v"]):
                    done["v"] = True
                    with transfers_lock:
                        transfers["n"] -= 1
                await send(message)
            try:
                await self.inner(scope, receive, counted)
            finally:
                if not done["v"]:
                    done["v"] = True
                    with transfers_lock:
                        transfers["n"] -= 1

    app.add_middleware(lambda inner: _CountTransfers(inner))

    class _CountAdmissions:
        # Keep the server's receive callable intact. After reading the body,
        # /admit probes it for disconnects with an already-cancelled scope.
        # BaseHTTPMiddleware adds an await before receive, so the probe would
        # always return False, even once the caller had closed its socket.
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] != "http" or scope.get("path") != "/admit":
                return await self.app(scope, receive, send)
            rec = drain_store.fence_for("")
            if rec is not None and rec["scope"] == "broker" and not rec.get("restart_id"):
                request = HTTPRequest(scope)
                response = _fenced(rec, request.headers.get("x-yakgrid-owner"))
                return await response(scope, receive, send)
            with admissions_lock:
                admissions["in_progress"] += 1
            try:
                return await self.app(scope, receive, send)
            finally:
                with admissions_lock:
                    admissions["in_progress"] -= 1

    app.add_middleware(_CountAdmissions)

    @app.get("/yakgrid/admissions")
    async def admissions_view():
        """Admissions this broker is handling right now (waiting for room included)."""
        open_ = [r["drain_id"] for r in drain_store.records.values() if r["state"] in _drains.OPEN]
        return {"in_progress": admissions["in_progress"], "draining": open_[0] if open_ else None,
                "drains": open_, "transfers": transfers["n"], "restarts": broker.restarts() if keeper else []}

    def _node_kinds(target: str) -> List[str]:
        # What the node reported to this broker (the roster), plus the catalog. The
        # catalog alone missed polyasr's and polytts's units, which carry no attributes
        # (xc-tower-ubuntu 2026-12-03: both fenced restarts refused with 404).
        want = target.rstrip("/")
        kinds = {k for (k, key) in (getattr(broker, "peer_units", None) or {}) if str(key).rstrip("/") == want}
        rows = broker.catalog.view() if getattr(broker, "catalog", None) is not None else []
        return sorted(kinds | {n for r in rows for n in r.get("names") or []
                               if any(v.get("node", "").rstrip("/") == want for v in (r.get("served_by") or {}).values())})

    def _node_service(target: str) -> Optional[str]:
        peer = next((p for p in broker.peers
                     if str(getattr(p, "base", "")).rstrip("/") == target.rstrip("/")), None)
        service = (getattr(peer, "_snap", None) or {}).get("service") if peer is not None else None
        if not service and target:
            # A node from before service reporting: on this host, the process
            # listening on its port names its systemd service.
            u = urllib.parse.urlparse(target)
            if u.port and u.hostname in _local_addresses():
                service = _drain_actions.service_listening_on(u.port)
        return service

    @app.post("/yakgrid/drain")
    async def drain_start(payload: dict = Body(default={})):
        """Fence new admissions for a scope until those in progress finish (`drained`).
        {scope: broker|unit|node, target, reason, deadline_s, owner}. Durable: see drains.py."""
        scope = payload.get("scope", "broker")
        target = payload.get("target")
        if scope not in _drains.SCOPES:
            raise HTTPException(400, f"scope must be one of {', '.join(_drains.SCOPES)} "
                                     "(a card drains through an exclusive lease)")
        if scope != "broker" and not target:
            raise HTTPException(400, f"scope {scope!r} needs a target")
        deadline_s = float(payload.get("deadline_s", 600))
        if not 0 < deadline_s <= 3600:
            raise HTTPException(400, "deadline_s must be in (0, 3600]")
        existing = drain_store.open_matching(scope, target if scope != "broker" else None)
        if existing is not None:
            return _drain_state(existing)
        if scope == "unit":
            kinds = [target]
        elif scope == "node":
            kinds = _node_kinds(target)
            if not kinds:
                raise HTTPException(404, f"no unit is served by node {target!r}")
        else:
            kinds = []
        action = payload.get("action")
        extra = {}
        if action is not None:
            if action not in _drain_actions.ACTIONS:
                raise HTTPException(400, f"action must be one of {', '.join(_drain_actions.ACTIONS)}")
            if scope == "unit":
                raise HTTPException(400, "a unit drain has no service to act on; drain its node")
            if scope == "broker":
                if action != "restart":
                    raise HTTPException(400, "a broker drain's only action is restart")
                service = _drain_actions.own_service()
            else:
                service = _node_service(target)
            if not service or not _drain_actions.valid_unit(service):
                raise HTTPException(409, f"{target or 'this broker'} names no service to act on: "
                                         "it reports none (a process node older than service "
                                         "reporting, or an attached provider) and no systemd "
                                         "service listens on its port here; drain without an "
                                         "action and restart it yourself")
            why = _drain_actions.unsupported(service, action)
            if why:
                raise HTTPException(409, why)
            extra = {"action": action, "service": service,
                     "ready_timeout_s": float(payload.get("ready_timeout_s", 240))}
            if action == "switch-release":
                rel = payload.get("release") or {}
                spec, why = _drain_actions.release_spec(rel)
                if spec is None:
                    raise HTTPException(400, why)
                extra["release"] = spec
        rec = drain_store.start(scope, target if scope != "broker" else None, kinds,
                                str(payload.get("reason") or ""), deadline_s, payload.get("owner"),
                                **extra)
        owners = sorted({o for _, o in _in_scope(rec) if o})
        rec = drain_store.update(rec["drain_id"], notified=owners)
        print(f"[yakgrid] drain {rec['drain_id']} {scope} {target or ''} "
              f"({rec['reason'] or 'no reason given'}): fencing new admissions"
              + (f" for {kinds}" if kinds else ""), flush=True)
        _drains.notify("drain-started", rec, owners)
        return _drain_state(rec)

    @app.get("/yakgrid/drain/{drain_id}")
    async def drain_status(drain_id: str):
        rec = drain_store.records.get(drain_id)
        if rec is None:
            raise HTTPException(404, "unknown drain")
        return _drain_state(rec)

    @app.delete("/yakgrid/drain/{drain_id}")
    async def drain_close(drain_id: str, outcome: str = "cancelled"):
        """Close a drain: `outcome=done` once its requester has acted, else `cancelled`.
        Owners told it started (and those refused during it) are told it ended. The drain
        endpoints are async: a drain must answer exactly when the broker is busiest
        (2026-12-03: sync ones waited behind a full thread pool and stranded four fences)."""
        rec = drain_store.records.get(drain_id)
        if rec is None:
            raise HTTPException(404, "unknown drain")
        if outcome not in ("done", "cancelled"):
            raise HTTPException(400, "outcome must be done or cancelled")
        if rec["state"] in _drains.ACTING:
            raise HTTPException(409, f"drain {drain_id} is {rec['state']}; it ends on its own")
        if rec["state"] in _drains.OPEN:
            rec = drain_store.update(drain_id, state=outcome)
            _drains.notify("drain-ended", rec, rec["notified"] + rec["refused_owners"])
        return _drain_state(rec)

    # ---- STANDING RESTART REQUESTS (restarts.py): "restart when you are done with this".
    if hasattr(broker, "exclusive_store") and getattr(broker, "dispatch", False):
        from . import restarts as _restarts

        def _restart_self(r: dict) -> Optional[str]:
            """Order this process's restart; why not, if systemd refuses."""
            handoff = (_drain_actions.ledger_handoff(broker.reservations)
                       if getattr(broker, "reservations", None) is not None else {})
            drain_store.update(r["drain_id"], state="acting", handoff=handoff)
            done = drain_runner.systemctl(["--no-block", "restart", r["service"]])
            return None if _drain_actions.ordered(done) else f"systemctl restart: {done.stderr.strip()[-300:]}"

        def _node_at_work(r: dict) -> List[str]:
            busy = _drain_actions.node_busy(r["target"])
            if not busy and r["service"] in ("yakgrid-llm.service",):
                try:        # its model must find room to come back (safe_restart.py asks the same)
                    root = r["target"].rstrip("/").removesuffix("/livestack")
                    why = keeper.guard.reload_pressure(root, keeper.url)
                except Exception as e:
                    why = f"cannot verify that its model would fit again: {e}"
                busy = [why] if why else []
            return busy

        def _tell_waiting() -> None:
            broker.fault_rev += 1       # `gpu_run` waits on it, and plans again

        try:
            guard = _restarts.load_guard()
        except Exception as e:
            guard = None
            print(f"[yakgrid] no restart guard, standing restart requests are refused: {e}", flush=True)
        if guard is not None:
            keeper = _restarts.Keeper(
                _restarts.Book(), broker, drain_store, drain_state=_drain_state, busy_now=_admissions_at_work,
                act=_restart_self, guard=guard, node_busy=_node_at_work, notify=_drains.notify, tell=_tell_waiting)
            keeper.url = f"http://127.0.0.1:{os.environ.get('LIVESTACK_BROKER_PORT', '8799')}"
            keeper.service = _drain_actions.own_service() or ""
            keeper.recover()
            broker.gate = keeper.gate
            broker.restarts = lambda: [r for r in keeper.view() if r["state"] in _restarts.OPEN]

            def _keep_restarts() -> None:
                while True:
                    time.sleep(float(os.environ.get("LIVESTACK_DRAIN_POLL_S", "1")))
                    keeper.tick()

            _threading.Thread(target=_keep_restarts, daemon=True, name="restart-keeper").start()

    @app.get("/yakgrid/restarts")
    def restarts_list():
        """Standing restart requests of this host, the last ended ones included."""
        return {"host": broker.host_id, "restarts": keeper.view() if keeper else []}

    @app.post("/yakgrid/restarts")
    def restarts_ask(payload: dict = Body(...)):
        """Restart this broker, or ``service`` (a systemd name or a node URL), once the work now
        running is done: {by, why, service?, expires_s?, hold_s?}. Asked twice it is one request."""
        if keeper is None:
            raise HTTPException(409, "this broker cannot restart itself: it is no host broker, or its release has no guard")
        by, why, name = (payload.get(k) for k in ("by", "why", "service"))
        if not all(isinstance(v, str) and v.strip() for v in (by, why)):
            raise HTTPException(400, "'by' and 'why' are required")
        limits = []
        for key, default, most in (("expires_s", _restarts.EXPIRES_S, _restarts.EXPIRES_MAX_S), ("hold_s", _restarts.HOLD_S, _restarts.HOLD_MAX_S)):
            v = payload.get(key, default)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= most:
                raise HTTPException(400, f"{key} is a number of seconds, {most:g} at most")
            limits.append(float(v))
        target, service, kinds = None, keeper.service, []
        if name is not None and name not in (keeper.service, keeper.service.removesuffix(".service")):
            if not isinstance(name, str) or not name:
                raise HTTPException(400, "service is a systemd name or a node URL")
            for base in sorted({str(getattr(p, "base", "")) for p in broker.peers} - {""}):
                found = _node_service(base)
                if name.rstrip("/") == base.rstrip("/") or (found and name in (found, found.removesuffix(".service"))):
                    target, service, kinds = base, found, _node_kinds(base)
                    break
            if target is None:
                raise HTTPException(404, f"no service {name!r} is registered with this broker")
        if not service or not _drain_actions.valid_unit(service):
            raise HTTPException(409, f"{target or 'this broker'} runs as no service that could be restarted")
        return keeper.ask(by=by.strip()[:120], why=why.strip()[:300], target=target, service=service, kinds=kinds,
                          expires_s=limits[0], hold_s=limits[1])

    @app.post("/yakgrid/restarts/{rid}/cancel")
    def restarts_cancel(rid: str, payload: dict = Body(...)):
        by = payload.get("by")
        if keeper is None or rid not in keeper.book.rows:
            raise HTTPException(404, "unknown request")
        if not isinstance(by, str) or not by.strip():
            raise HTTPException(400, "'by' is required")
        try:
            return keeper.cancel(rid, by.strip()[:120], payload.get("take_over") is True)
        except _restarts.Refused as e:
            raise HTTPException(409, str(e))

    @app.post("/admit")
    def admit(http_request: HTTPRequest, payload: dict = Body(...), authorization: str = Header(None)):
        # Unit and node drains fence by kind, which only the body names (the broker scope
        # is fenced before the body is read, in `_CountAdmissions`).
        kind = payload.get("kind") or ""
        owner = payload.get("owner") or http_request.headers.get("x-yakgrid-owner")
        # Every answer names the request it answers, so a refusal can be traced through
        # the broker's journal and decisions (2026-12-04: a FLUX painting was refused with
        # nothing to look up).
        payload.setdefault("id", f"{kind or 'req'}-{uuid.uuid4().hex[:12]}")

        def named(out):
            return {**out, "request_id": payload["id"]} if isinstance(out, dict) else out
        rec = drain_store.fence_for(kind) if kind else None
        if rec is not None and rec["scope"] != "broker":
            return named(_fenced(rec, owner, kind))
        token = object()
        with admissions_lock:
            admissions["inflight"][token] = (kind, owner, payload["id"])
        try:
            # Counted first and looked at then: a hold that begins now either sees this one or is seen.
            # The load a leaseholder asks for is part of the work the hold waits for.
            if payload.get("device_lease_id") is None and payload.get("device_lease_ids") is None:
                rec = _held()
                if rec is not None and payload.get("exclusive_device") is not True:
                    return named(_sent_away(rec, payload, owner))
            return named(_admit(http_request, payload, authorization))
        finally:
            with admissions_lock:
                admissions["inflight"].pop(token, None)

    def _admit(http_request: HTTPRequest, payload: dict, authorization: Optional[str]):
        def caller_gone() -> bool:
            # A waiting caller that hung up (killed, or its own caller left)
            # must not keep a place in line or be granted a device for nobody.
            # Sync endpoints run in anyio's worker threads, so ask the loop.
            import anyio.from_thread
            return anyio.from_thread.run(http_request.is_disconnected)

        kind = payload.get("kind") or ""
        requires = payload.get("requires") or {}
        # An exclusive device request claims a card, not a unit: `exclusive_run` (histo
        # training on zz-tower0) admits with no kind.
        if not kind and not requires and payload.get("exclusive_device") is not True:
            raise HTTPException(400, "'kind' or 'requires' is required")
        # WHO, before the request is planned — exactly as /fleet/admit: the
        # credential decides the owner; the body is consulted only for a
        # principal that was granted delegation, and only inside its prefix.
        # With no auth SOURCE configured (None) this is skipped entirely and
        # the owner comes from the body, byte-for-byte the unauthenticated
        # behaviour. An empty-but-configured table ({}: refused file,
        # malformed source) is the opposite state — auth ON with nobody
        # admitted, failing closed.
        principals = getattr(broker, "fleet_principals", None)
        if principals is not None:
            from .fleet_auth import AuthError, authenticate
            try:
                owner, principal = authenticate(
                    principals, authorization, payload.get("owner"))
            except AuthError as e:
                # 403 from a DELEGATING principal is ledgered under the
                # principal's name: a known caller tried to spend capacity
                # outside the prefix it was granted, and that attempt is a
                # fact a retrospective needs. A fixed principal naming a
                # mismatched owner is a caller confusing its own identity —
                # refused, and recorded against NEITHER owner, because nothing
                # was spent and attributing a refusal to an account it never
                # acted as would pollute that account's record. A 401 has no
                # principal to name, so it writes nothing.
                if e.status == 403:
                    from .fleet_auth import bearer_token, principal_for
                    try:
                        who = principal_for(principals,
                                            bearer_token(authorization))
                    except AuthError:
                        who = None
                    if who is not None and who.delegates:
                        broker.emit_admit(
                            {"kind": kind or None, "candidates": [],
                             "target": None, "reason": e.detail,
                             "refused": "auth_prefix"},
                            {"owner": payload.get("owner") or None,
                             "principal": who.name,
                             "refused": e.detail})
                raise HTTPException(e.status, e.detail)
        else:
            owner, principal = (payload.get("owner", "consumer"), None)
        req = Request(id=payload.get("id", f"{kind or 'req'}-{int(time.monotonic() * 1000)}"),
                      kind=kind, owner=owner,
                      created_at=time.monotonic(),
                      selector=payload.get("selector") or {},
                      requires=requires,
                      # Set only when a fronting engine vouched for `owner`
                      # via its inbound X-YakGrid-Owner header; the Grant
                      # record carries it so the ledger can tell an asserted
                      # owner from the engine's own identity. Never trusted
                      # from an anonymous caller to LIFT an owner — it only
                      # annotates whichever owner the credential path resolved.
                      owner_asserted=bool(payload.get("owner_asserted")))
        # How long the caller can wait, by any of the names YakGrid accepts elsewhere
        # (a facade reads `yakgrid_wait_s` and the `X-YakGrid-Wait-S` header): the
        # largest wins. 2026-12-04: histo's ASR admits sent `yakgrid_wait_s` 900 and the
        # header, this read only `wait_s`, and every one was planned once and refused at
        # once, so the waiter-fairness rule never weighed them against flash_next.
        wait_s = 0.0
        for name, raw in (("wait_s", payload.get("wait_s")),
                          ("yakgrid_wait_s", payload.get("yakgrid_wait_s")),
                          ("X-YakGrid-Wait-S", http_request.headers.get("x-yakgrid-wait-s"))):
            if raw is None or raw == "":
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                raise HTTPException(400, f"'{name}' must be a number of seconds")
            if isinstance(raw, bool) or not 0 <= value <= ADMIT_WAIT_MAX_S:
                raise HTTPException(400, f"'{name}' must be between 0 and {ADMIT_WAIT_MAX_S:g}")
            wait_s = max(wait_s, value)
        exclusive = payload.get("exclusive_device", False)
        if type(exclusive) is not bool:
            raise HTTPException(400, "exclusive_device must be a boolean")
        device_lease_id = payload.get("device_lease_id")
        device_lease_ids = payload.get("device_lease_ids")
        if device_lease_ids is not None:
            if (device_lease_id is not None or exclusive
                    or not isinstance(device_lease_ids, list) or not device_lease_ids
                    or any(not isinstance(value, str) or not value for value in device_lease_ids)
                    or len(set(device_lease_ids)) != len(device_lease_ids)):
                raise HTTPException(400, "device_lease_ids must be a nonempty unique list without other lease fields")
            device_lease_id = device_lease_ids[0]
        if exclusive:
            min_free_bytes = payload.get("min_free_bytes")
            if type(min_free_bytes) is not int or min_free_bytes <= 0:
                raise HTTPException(400, "exclusive acquisition requires positive min_free_bytes")
            # `wait_s` on an exclusive admission is how long the caller will
            # queue behind ANOTHER request's lease on the device (FIFO per
            # device); `wait_timeout_s` then bounds a stuck drain, while a busy
            # tenant finishing its work is waited for within `wait_s`.
            try:
                return broker.acquire_exclusive(
                    req, req.selector.get("device_id"), min_free_bytes,
                    payload.get("wait_timeout_s", 240.0), payload.get("ttl_seconds", 120.0),
                    queue_wait_s=wait_s, caller_gone=caller_gone,
                    **({"asks_again": True} if payload.get("asks_again") is True else {}))
            except Exception as e:
                if (str(e) == "exclusive acquisition requires a local non-hosted device"
                        and time.monotonic() - state["started"] < float(os.environ.get("LIVESTACK_STARTUP_GRACE_S", "45"))):
                    # Whoever a restart sent away is back before this broker has read its nodes.
                    return {**starting("that card"), "exclusive_device": True, "device_id": req.selector.get("device_id")}
                return {"granted": False, "exclusive_device": True,
                        "reason": str(e), "device_id": req.selector.get("device_id")}
        if device_lease_id is not None:
            lease = broker.exclusive_store.get_lease(device_lease_id)
            lease_device = lease.get("device_id") if lease is not None else None
            selected_device = req.selector.get("device_id") or lease_device
            if not broker.valid_exclusive_owner(device_lease_id, owner, selected_device):
                return {"granted": False, "reason": "invalid, expired, or mismatched device_lease_id",
                        "device_id": req.selector.get("device_id")}
            if selected_device != req.selector.get("device_id"):
                req = replace(req, selector={**req.selector, "device_id": selected_device})
            if device_lease_ids is not None:
                leases = [broker.exclusive_store.get_lease(value) for value in device_lease_ids]
                if (any(lease is None for lease in leases)
                        or len({lease["device_id"] for lease in leases}) != len(leases)
                        or any(not broker.valid_exclusive_owner(value, owner, lease["device_id"])
                               for value, lease in zip(device_lease_ids, leases))):
                    return {"granted": False, "reason": "invalid, expired, or mismatched device_lease_ids",
                            "device_id": selected_device}
        # NOTE on the degrade branch below. It answers `granted: True` for ANY
        # exception, which tells the caller to proceed — and a caller that loads
        # a model on that word puts it on a card the planner never cleared.
        # Observed 2026-09-07: a KeyError inside planning came back as
        # permission, and a node ran vLLM into a card still holding a 22 GB
        # model. The narrow fix is below: a plan that places nothing now answers
        # `granted: False` with a reason, so a refusal and an outage stop
        # looking alike. Distinguishing FAULTS from refusals inside
        # `plan_and_apply` is the remaining half and wants its own change.
        # `wait_s`: how long the caller can wait for room. A refusal inside the
        # window is not an answer — the request stays here, planned again as
        # the fleet changes (a unit registering, a device being cleared), and
        # each pass renews the unmet-demand signal the reconcile loop prepares
        # room from. Waiters for the same requirement are served in arrival
        # order; a different requirement is never held up behind them.

        admit_started = time.monotonic()
        yields = _drains.Yields(drain_store, req.id, owner)

        def attempt():
            # What this request can still wait: a protected load (planner
            # `_protected`) stands aside only when its protection outlasts it. A
            # request that declares no wait has stated no budget to weigh, and
            # does not override (it is refused now and asks again).
            budget_req = (replace(req, wait_budget_s=max(0.0, wait_s - (time.monotonic() - admit_started)))
                          if wait_s > 0 else req)
            drained = {} if kind or not requires else drain_store.drained_kinds()
            if drained:
                budget_req = replace(budget_req, exclude_kinds=frozenset(drained))
                from .planner import _specialist_only, _unit_satisfies
                units = getattr(broker, "_last_units", {}) or {}
                able = [k for k, u in units.items()
                        if _unit_satisfies(u, requires) and not _specialist_only(u, requires)]
                if able and all(k in drained for k in able):
                    # Everything that could serve it is drained: the answer a named kind gets.
                    drain_store.note_refused(drained[able[0]]["drain_id"], owner)
                    return _fence_answer(drained[able[0]])
            try:
                if device_lease_id is None:
                    p = broker.plan_and_apply([budget_req], state["last_evicted_at"])
                else:
                    p = broker.plan_and_apply([budget_req], state["last_evicted_at"], device_lease_id)
            except Exception as e:  # a peer down etc. — degrade: let the caller proceed
                if device_lease_id is not None:
                    return {"granted": False, "reason": str(e), "device_id": req.selector.get("device_id")}
                if wait_s > 0:
                    # A request that can wait is not answered by a fault in one planning
                    # pass: it stays in line and is planned again (the wait loop below), and
                    # only a fault that outlasts its window is its answer. 2026-12-04 on
                    # xc-tower-ubuntu: making room for a FLUX painting (yakgrid_wait_s 3600)
                    # evicted inkling_mini while it was serving, the evict timed out after
                    # 60 s, and the painting was answered "degraded" and refused at once.
                    print(f"[hostbroker] admit {req.id} kind={kind or None}: planning raised "
                          f"{type(e).__name__}: {e} -- the request keeps waiting", flush=True)
                    return {"granted": False, "device_id": None, "plan": {},
                            "reason": f"planning failed: {type(e).__name__}: {e}",
                            "defer_reason": f"planning failed: {type(e).__name__}: {e}"}
                # Said out loud: an answer that lets the caller proceed without
                # arbitration left no trace here, so a node's 503 during a cold
                # load had nothing to be traced to (xc-tower-ubuntu 2026-12-02).
                print(f"[hostbroker] admit {req.id} kind={kind or None} requires={requires or None}: "
                      f"planning raised {type(e).__name__}: {e} -- answering degraded", flush=True)
                return {"granted": True, "device_id": None, "degraded": f"{type(e).__name__}: {e}"}
            _track(p)
            if getattr(broker, "dispatch", True):       # an observe-only broker moves nothing
                yields.sync({y.kind: y.reason for y in p.of(Yield) if y.request_id == req.id})
            grant = next((g for g in p.of(Grant) if g.request_id == req.id), None)
            dev = grant.device_id if grant is not None else None
            defer = next((d.reason for d in p.of(Defer) if d.request_id == req.id), None)
            if dev is None and defer and "host memory" in defer:
                # DRAIN, DON'T KILL (host_ledger.py): a model load that does not
                # fit the host's RAM is written to the ledger as WAITING, so task
                # placement admits no new attempt here until it does. The caller
                # keeps asking (yakgrid-llm retries a host-memory defer), and each
                # ask refreshes the entry; when it stops, the entry lapses.
                from .planner import _unit_satisfies
                units = getattr(broker, "_last_units", {}) or {}
                broker.note_waiting(
                    [k for k, u in units.items()
                     if (k == kind or (requires and _unit_satisfies(u, requires)))],
                    defer)
            if dev is None and not_ready_yet(defer):
                return {**starting(defer), "device_id": None, "plan": p.summary(),
                        "defer_reason": defer}
            served_kind = grant.kind if grant is not None else None
            lease_id = None
            if dev is not None and broker.device_config.get(dev, {}).get("hosted"):
                # A hosted grant is only half-done until the ledger knows: without a
                # lease the next admit would double-book the same concurrency slot.
                # A checkout failure must NOT void the grant — the caller got its
                # device; the ledger is bookkeeping, and snapshot expiry heals it.
                try:
                    lease_id = broker.hosted_checkout(dev, served_kind or kind, req.owner)
                except Exception as e:
                    print(f"[yakgrid] hosted checkout failed dev={dev}: {e}", flush=True)
            return {"granted": dev is not None, "device_id": dev, "plan": p.summary(),
                    # WHICH unit satisfied it. A caller that asked for "an llm >= 20B"
                    # has no other way to know what it got, and it needs the name to
                    # address the completion.
                    "kind": served_kind,
                    # How much room the unit actually has, so the node can size the
                    # engine to it instead of an operator guessing a fraction.
                    "budget": dict(grant.budget) if grant is not None else {},
                    # A split unit: every card it was granted (primary =
                    # `device_id` first) and what it may use on each.
                    **({"devices": list(grant.devices),
                        "budgets": {d: dict(b) for d, b in grant.budgets.items()},
                        "shares": {d: dict(b) for d, b in grant.shares.items()}}
                       if grant is not None and grant.devices else {}),
                    "lease_id": lease_id,
                    **({} if dev is not None else
                       {"reason": "the planner could not place it on any device",
                        # The planner's own words, so a node can tell "no unit
                        # like that is known" (a transient registration gap) from
                        # "known, and not placed" (a refusal to respect).
                        "defer_reason": next((d.reason for d in p.of(Defer)
                                              if d.request_id == req.id), None)})}

        if wait_s <= 0:
            return attempt()
        wait_key = json.dumps([kind, requires, req.selector], sort_keys=True, default=str)
        deadline = time.monotonic() + wait_s
        # The broker keeps one arrival order per device across kinds: this
        # request lets an exclusive acquisition that arrived before it go
        # first, and an exclusive one arriving later yields to it (see
        # HostBroker.admission_waiting). Brokers without it plan as before.
        from contextlib import nullcontext
        holding = getattr(broker, "admission_waiting", None)
        if device_lease_id is not None:
            # A request that holds the device's lease is the work that lease
            # was taken for, and every exclusive waiter there is waiting for
            # it to finish: yielding to them is a deadlock. Observed
            # 2026-11-03 on node-a: a FLUX request held both GPUs and
            # its own unit load waited 37 min behind a later inpaint request
            # queued for those GPUs, until that request's 3600 s window ran out.
            holding = None
        arrived = broker._now() if holding else 0.0
        if holding and keeper is not None:
            back = broker.take_place(req.id, owner, kind=kind or json.dumps(requires, sort_keys=True))
            arrived = arrived if back is None else back
        outcome = "cancelled"
        try:
            with admit_queue.waiting(wait_key, req.id), (holding(req, arrived) if holding else nullcontext()):
                while True:
                    held = _held() if holding else None
                    if held is not None:
                        return _sent_away(held, payload, owner, arrived)
                    if admit_queue.is_head(wait_key, req.id) and not (
                            holding and broker.exclusive_ahead(req, arrived)):
                        attempted_at = broker._now() if holding else 0.0
                        out = attempt()
                        if out.get("granted"):
                            outcome = "done"
                        if out.get("granted") or out.get("draining") or time.monotonic() >= deadline:
                            return out
                        if holding:
                            broker.admission_deferred(req.id, attempted_at)
                        gone = getattr(broker, "service_out", lambda *_: None)(kind, requires)
                        if gone:
                            # Every card that could serve it is out of service: say so now, and
                            # the caller asks another host instead of waiting for this one.
                            return {**out, "reason": f"out of service: {gone}", "defer_reason": f"out of service: {gone}"}
                    elif time.monotonic() >= deadline:
                        # This waiter did not get to run. A planner denial at
                        # the head keeps its own answer, even at the deadline.
                        return {"granted": False, "device_id": None, "plan": {},
                                "queue_error": "queue_deadline_exceeded",
                                "reason": ("still waiting behind earlier requests for the same requirement"
                                           " or for the device"),
                                "defer_reason": None}
                    else:
                        yields.sync({})
                    if caller_gone():
                        return {"granted": False, "device_id": None, "plan": {},
                                "reason": "caller_gone", "defer_reason": None}
                    fence = drain_store.fence_for(kind or "")
                    if fence is not None:
                        # A request still waiting for room is not work in progress: a drain that
                        # began meanwhile tells it to ask again (callers do, within their budget)
                        # rather than holding every admission on the host for its whole wait.
                        # 2026-12-03: a FLUX painting waiting with yakgrid_wait_s 3600 would have
                        # kept xc-tower-ubuntu's broker drain fencing for an hour.
                        return _fence_answer(fence)
                    time.sleep(min(ADMIT_WAIT_POLL_S, max(0.0, deadline - time.monotonic())))
        finally:
            # Granted, refused, timed out or gone: its hold on other units ends with it.
            yields.close(outcome)

    def _card_fault(lease_id: str) -> dict:
        """What a program on a card that has just been fenced is told: its results are in doubt and
        its card may be gone. It is not stopped for it."""
        if not hasattr(broker, "faults"):
            return {}
        device = ((broker.reservations.shared.get(lease_id) or {}).get("device") if lease_id.startswith("shared-lease-")
                  else (broker.exclusive_store.get_lease(lease_id) or {}).get("device_id"))
        rec = broker.faults.parts.get(f"device:{device}")
        if not rec or not rec["fences"] or not broker.faults.out(f"device:{device}"):
            return {}
        return {"device_fault": {"device_id": device, "reason": rec["reason"], "hard": rec["hard"], "since": rec["since"]}}

    # `:path`, because a fleet lease id names its device and a hosted device
    # id is a URL (`http://100.64.215.1:8190-<ms>-<seq>`). A bare `{lease_id}`
    # cannot match once the server decodes the `%2F`s, so every release and
    # heartbeat for such a lease was a 404 and it lived out its TTL — enough
    # to hold a caller's whole quota between calls (attune, 2026-09-23).
    @app.post("/lease/{lease_id:path}/heartbeat")
    def lease_heartbeat(lease_id: str, payload: Optional[dict] = Body(default=None)):
        """Proof of life from a hosted leaseholder. Unknown/expired is a False,
        not an error — the answer the client needs is 'do I still hold the slot'."""
        if lease_id.startswith("device-lease-"):
            return {"ok": broker.exclusive_heartbeat(lease_id, (payload or {}).get("ttl_seconds", 120.0)),
                    **_card_fault(lease_id), **(keeper.news() if keeper else {})}
        if lease_id.startswith("shared-lease-"):
            claim = (payload or {}).get("shared")
            return {**broker.share_heartbeat(lease_id, _share_ttl(payload or {}), None if claim is None else _share_claim(claim)),
                    **_card_fault(lease_id), **(keeper.news() if keeper else {})}
        return {"ok": broker.hosted_heartbeat(lease_id)}

    @app.post("/lease/{lease_id:path}/release")
    def lease_release(lease_id: str, payload: Optional[dict] = Body(default=None)):
        """Hand the slot back. An optional body ``{"status": "ok"|"failed",
        "wall_s": <seconds>}`` reports how the job went; it becomes the
        lease's `caller_ok`/`job_wall_s` outcome (scheduler-policy-routine
        §1). A value that is not exactly that shape is REFUSED (422), never
        coerced: an outcome that was guessed is worse than none."""
        extra = _release_report(payload or {})
        if lease_id.startswith("device-lease-"):
            return {"ok": broker.exclusive_release(lease_id)}
        if lease_id.startswith("shared-lease-"):
            return {"ok": broker.share_release(lease_id)}
        return {"ok": broker.hosted_release(lease_id, **extra)}

    @app.post("/device-requests/{request_id}/cancel")
    def cancel_device_request(request_id: str, payload: dict = Body(...)):
        """Cancel an exclusive request by id (an `exclusive_run` interrupted while its
        admission was still draining). Durable: a request cancelled before the broker
        began it is refused when it arrives."""
        try:
            accepted = broker.exclusive_store.cancel_request(request_id, payload.get("owner"),
                                                             broker._now())
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        broker.drop_place(request_id)
        return {"ok": accepted}

    @app.get("/yakgrid/faults")
    def faults_view():
        """Every device, service and host recorded as not healthy: state, since when, who or what
        set it, the evidence, what clears it. ``watch`` says how well this broker can see."""
        watch = getattr(broker, "fault_watch", None)
        logs = [d.log_state for d in (watch.detectors if watch else []) if hasattr(d, "log_state")]
        return {"host": broker.host_id, "parts": broker.faults_view(), "restarts": broker.restarts_view(), "cards": broker.faults.cards,
                "bad_jobs": broker.outcomes.bad_jobs() if broker.outcomes else [],
                "links": {h: r["how"] for h, r in broker.reach.items()},
                "watch": {"running": watch is not None, "kernel_log": logs[0] if logs else None,
                          "proving": dict(watch.proving) if watch else {}}}

    @app.get("/yakgrid/faults/work")
    def faults_work(part: str, hours: float = 48.0):
        """What a card did in the ``hours`` before now, for the owners to recheck after a fault that
        may have given wrong results. ``at_fence`` is the list kept when it was fenced."""
        from .faults import valid_part
        if not valid_part(part) or not part.startswith("device:"):
            raise HTTPException(400, "part is device:<id>")
        rec = broker.faults.parts.get(part) or {}
        return {"part": part, "work": broker.work_done(part, time.time() - hours * 3600), "at_fence": rec.get("recheck") or []}

    @app.post("/yakgrid/faults")
    def faults_act(payload: dict = Body(...)):
        """``retire``, ``repair``, ``reboot``, ``return`` a part; ``report`` a wrong result from a card;
        ``note`` something in its history, which changes no state;
        ``prove`` a card that is out of service; ``outcome`` of a program (`exclusive_run`)."""
        from .faults import Refused, valid_part
        action, part, by, why = (payload.get(k) for k in ("action", "part", "by", "why"))
        try:
            if not valid_part(part):
                raise Refused("a part is device:<id>, service:<device>/<model> or host:<id>")
            if action == "outcome":
                if (part.startswith("device:") and broker.outcomes is not None and isinstance(payload.get("job"), str)
                        and isinstance(payload.get("ok"), bool)):
                    broker.outcomes.add(payload["job"], part, payload["ok"], str(payload.get("detail") or ""))
                return {"ok": True}
            if not isinstance(by, str) or not by.strip():
                raise Refused("'by' is required")
            if action == "report":
                if not isinstance(why, str) or not why.strip():
                    raise Refused("'why' is required: what was computed, and what was right")
                if not part.startswith("device:") or part[7:] not in broker.faults.cards:
                    raise Refused("report a card to the broker of its own host")
                broker.faults.observe(part, "report", False, "wrong-result", f"{by.strip()[:80]}: {why}", sure=True, hard=True)
                return broker.faults.view_one(part)
            if action == "note":
                at = payload.get("at")
                if at is not None and (isinstance(at, bool) or not isinstance(at, (int, float))):
                    raise Refused("at is a number of seconds since 1970")
                return broker.faults.note(part, by, why, at)
            if action == "prove":
                if broker.fault_watch is None:
                    raise Refused("this broker runs no fault watch")
                return broker.fault_watch.prove(part, payload.get("minutes", 10), by.strip()[:80])
            back = payload.get("back_in_s")
            if back is not None and (isinstance(back, bool) or not isinstance(back, (int, float))):
                raise Refused("back_in_s is a number of seconds")
            row = broker.faults.act(part, action, by, why, until=None if back is None else time.time() + back,
                                    take_over=payload.get("take_over") is True, without_proof=payload.get("without_proof") is True)
            if action == "return" and broker.fault_watch is not None:
                broker.fault_watch.due.clear()      # its watch begins with a reading
            return row
        except Refused as e:
            raise HTTPException(409, str(e))

    @app.post("/yakgrid/faults/recheck")
    def faults_recheck(payload: Optional[dict] = Body(default=None)):
        """Measure ``part`` (or everything here) again now, and answer with what was found: whatever
        has just repaired something calls this. It only looks, so anyone may call it."""
        from .faults import Refused, valid_part
        part = (payload or {}).get("part")
        if part is not None and not valid_part(part):
            raise HTTPException(400, "a part is device:<id>, service:<device>/<model> or host:<id>")
        if getattr(broker, "fault_watch", None) is None:
            raise HTTPException(409, "this broker runs no fault watch")
        host = part.split(":", 1)[1].split("/", 1)[0] if part else None
        base = next((e.split("=", 1)[1] for e in broker.link_peers if e.split("=", 1)[0] == host), None)
        if base and not part.endswith("/yakgrid-broker") and not (payload or {}).get("asked_by"):
            try:                        # only its own broker can measure it
                got = _post_json(base.rstrip("/") + "/yakgrid/faults/recheck", {"part": part, "asked_by": broker.host_id})
                broker.measure_links(only={host})
                return got
            except Exception:
                pass                    # it does not answer: then the link is what there is to measure
        try:
            rows = broker.fault_watch.recheck(part)
        except Refused as e:
            raise HTTPException(429, str(e))
        return {"host": broker.host_id, "parts": rows}

    @app.post("/yakgrid/faults/changed")
    def faults_changed(payload: dict = Body(...)):
        """Another broker's record has changed: read it again now. The body is only its name."""
        host = payload.get("host")
        known = isinstance(host, str) and host in {e.split("=", 1)[0] for e in broker.link_peers}
        if known and hasattr(broker, "fault_hints"):
            broker.fault_hints.add(host)
            broker.fault_hinted.set()
        return {"ok": known}

    @app.get("/yakgrid/faults/wait")
    async def faults_wait(rev: int, timeout: float = 25.0):
        """Answers when anything known here has changed since ``rev``, or after ``timeout``."""
        import asyncio
        until = time.monotonic() + min(max(timeout, 0.0), 30.0)
        while getattr(broker, "fault_rev", 0) == rev and time.monotonic() < until:
            await asyncio.sleep(0.2)
        return {"rev": getattr(broker, "fault_rev", 0)}

    # `:path`: a device id names its host (`node-d/2aef6b61`), so a bare
    # `{device_id}` 404s on every real card.
    @app.post("/devices/{device_id:path}/hold")
    def device_hold(device_id: str, payload: dict = Body(...)):
        """Reserve (``{"reason": "..."}``) or release (``{"reason": null}``) a
        discovered device for a human. Takes effect on the next snapshot."""
        broker.set_device_hold(device_id, payload.get("reason"))
        return {"ok": True, "holds": dict(broker.device_holds)}

    @app.post("/devices/{device_id}/health")
    def device_health(device_id: str, payload: dict = Body(...)):
        """A hosted backend reporting its own health (or an operator forcing it).
        The gate is a plain boolean; 'detail' is for humans reading /status."""
        available = bool(payload.get("available", True))
        broker.set_hosted_available(device_id, available)
        probe_state[device_id] = {"cmd": None, "ok": available,
                                  "tail": payload.get("detail", ""),
                                  "at": time.monotonic(), "source": "reported"}
        return {"ok": True}

    meshlink_log = meshlink_runtime.RateLimitedLog(
        lambda m: print(m, flush=True))

    @app.post("/peers")
    def register(payload: dict = Body(...)):
        """A node reporting for duty.

        This is the endpoint that makes starting a model server the only action
        required: no LIVESTACK_PEERS edit, no broker restart. Idempotent on
        facade_url, so a node restart re-registers and a broker restart refills
        from the nodes within one heartbeat — the same soft-state property the
        broker already claims for placements, extended to membership.
        """
        url = (payload.get("facade_url") or "").strip()
        if not url:
            raise HTTPException(400, "'facade_url' required")
        try:
            return broker.register_url(
                url,
                make_peer=lambda u: make_peer(
                    u, priorities=DEFAULT_PRIORITIES,
                    fallback_footprints=DEFAULT_FOOTPRINTS,
                    control_token=getattr(broker, "node_control_token", None)),
                host_id=payload.get("host_id"),
                device_id=payload.get("device_id"),
                region=payload.get("region"),
                # Who this node is pooled for, as the operator or the
                # enrolling hub stated it. Passed through uninterpreted:
                # the roster records the grant; the admission path enforces
                # it (`fleet_admit.targets_from_view`).
                scope=payload.get("scope"),
                # The provisioning operation that created this node, as the
                # node states it. Recorded uninterpreted; the operation store
                # is what joins it back to the create it paid for.
                operation_id=payload.get("operation_id"),
                kinds=payload.get("kinds"),
                readiness=payload.get("readiness"),
            )
        except RosterFull as e:
            raise HTTPException(429, str(e))
        except meshlink_runtime.MeshlinkUnavailable as e:
            # A mesh:// announce this host cannot dial. Named and bounded: 503
            # with the degradation, one log line per window — not a 500 and a
            # traceback per retry (~20/min for days on node-a).
            meshlink_log("peers-mesh", f"[hostd] POST /peers refused {url!r}: "
                         f"{e.degradation}: {e.reason}")
            raise HTTPException(503, {"degradation": e.degradation,
                                      "detail": e.reason, "missing": e.missing})

    @app.get("/peers")
    def peers():
        """Membership with per-peer state and how long each has been unseen —
        so 'is that node gone, or did it blip?' is answerable without grepping
        a log that used to print the same line every 5 seconds.

        Also the CHEAP endpoint, and that is load-bearing: it is what other
        brokers time to measure the link between hosts, and what they read this
        broker's own `links` row from. `/status` would refresh every node on this
        host per caller, so a collector polling it would multiply this host's
        probe cost by the number of collectors.
        """
        return {"host_id": broker.host_id,
                "peers": broker.membership_snapshot(),
                "links": {k: round(v, 1) for k, v in broker.link_ms.items()},
                # What this broker knows to be broken, and whom it reaches: the other brokers
                # adopt what a person said and need a second witness to call a host down.
                **({"boot_id": broker.faults.boot_ids.get(broker.host_id), "faults": broker.faults.published(),
                    "reach": {h: r["how"] for h, r in broker.reach.items()},
                    "outcomes": broker.outcomes.published() if broker.outcomes else [],
                    "restarts": broker.restarts(), "cards": len(broker.faults.cards)} if hasattr(broker, "faults") else {})}

    @app.get("/yakgrid/device-leases")
    async def device_leases_view():
        """The active exclusive device leases, and nothing else: what a node asks to know
        whether its card is held. Async and one SQLite read, so it answers even when every
        worker thread is busy (unlike `/fleet`, which probes every node)."""
        faults = getattr(broker, "faults", None)
        return {"device_leases": broker.exclusive_store.active(),
                "out_of_service": {d: why for d in (faults.cards if faults else {}) for why in [broker.device_out(d, loads=False)] if why}}

    @app.get("/status")
    def status():
        out = []
        for peer in broker.peers:
            try:
                out.append(peer.refresh())
            except Exception as e:
                out.append({"error": str(e)})
        queue_depths, queue_depth_complete = _queue_depths_from_status_peers(out)
        try:
            counters = broker.status_counters(
                queue_depths=queue_depths,
                queue_depth_complete=queue_depth_complete,
            )
        except Exception as e:
            print(f"[yakgrid] status counter projection failed: {type(e).__name__}: {e}",
                  flush=True)
            counters = {"error": "counter_projection_failed",
                        "queue_depth_complete": False}
        # Hosted backends have no peer to report them, so their health and the
        # prober's view surface here — otherwise a gated-off build host is
        # invisible exactly when you need to see why.
        hosted = {}
        for did, cfg in broker.device_config.items():
            if not cfg.get("hosted"):
                continue
            hosted[did] = {"available": broker.hosted_available.get(did, True),
                           "probe": probe_state.get(did)}
        return {"peers": out, "membership": broker.membership_snapshot(),
                "last_evicted_at": state["last_evicted_at"], "hosted": hosted,
                "host_id": broker.host_id,
                "host_health": broker.host_health.read(),
                "local_gpus": gpus.view() if (gpus := getattr(broker, "local_gpus", None)) else None,
                "meshlink": meshlink_runtime.probe(),
                "links": {k: round(v, 1) for k, v in broker.link_ms.items()},
                # Active exclusive device leases: a provider facade defers its own model
                # startup while one names its card (`process_node_warm_fence`).
                "device_leases": broker.exclusive_store.active(),
                "counters": counters}

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def dashboard():
        """The fleet resource map, for a person rather than a consumer.

        Served by whichever broker is asked: a host broker draws the machine it
        arbitrates, the fleet broker draws every machine it can see. It is a
        VIEW — it polls `/fleet` and offers no button that warms, evicts or
        reclaims, because one card has one master (this one, if it dispatches)
        and a page that could preempt from a phone is a second one.
        """
        return HTMLResponse(ui_page())

    from .weights import FetchJobs, FetchLedger
    fetch_jobs = FetchJobs()
    fetch_ledger = FetchLedger()

    def _local_root(row, weights_path: str, kind: Optional[str] = None) -> Optional[str]:
        """Where ``weights_path`` is on THIS host: as given when absolute; else under the
        working directory of a node here that serves the row, or (``kind``) of any node here
        that runs that worker kind (it is where the weights would go). Relative paths keep a
        unit's identity the same on every host (polytts `models/<checkpoint>`)."""
        if os.path.isabs(weights_path):
            return weights_path
        here = [v.get("launch") for v in (row.get("served_by") or {}).values()
                if v.get("host") == broker.host_id and v.get("launch")]
        if not here and kind:
            here = [v.get("launch") for r in (broker.catalog.view() if broker.catalog else [])
                    for v in (r.get("served_by") or {}).values()
                    if v.get("host") == broker.host_id and (v.get("launch") or {}).get("kind") == kind]
        if not here and kind:
            # The nodes' own live reports: a node whose units carry no attributes is not in the
            # catalog, but it still says how it runs (xc-mac-studio's polytts, 2026-12-03).
            here = [(getattr(p, "_snap", None) or {}).get("launch") for p in broker.peers
                    if ((getattr(p, "_snap", None) or {}).get("launch") or {}).get("kind") == kind]
        cwd = next((l.get("cwd") for l in here if l and l.get("cwd")), None)
        return os.path.join(cwd, weights_path) if cwd else None

    def _served_here():
        """(Hugging Face models, weights paths on this host) of the units a node here serves."""
        models, roots = set(), set()
        for r in (broker.catalog.view() if getattr(broker, "catalog", None) else []):
            if any(v.get("host") == broker.host_id for v in (r.get("served_by") or {}).values()):
                a = (r.get("identity") or {}).get("attributes") or {}
                if isinstance(a.get("weights_path"), str):
                    root = _local_root(r, a["weights_path"])
                    if root:
                        roots.add(root)
                elif isinstance(a.get("model"), str) and "/" in a["model"]:
                    models.add(a["model"])
        return models, roots

    def _keep_served_weights():
        """Mark the weights of every unit a node here serves so disk cleaners keep them."""
        from .weights import mark_kept, repo_dir
        models, roots = _served_here()
        return mark_kept([repo_dir(m) for m in sorted(models)] + sorted(roots),
                         f"YakGrid: weights of a unit served on {broker.host_id}; do not reap "
                         f"(livestack weights.mark_kept)")

    def _keep_loop():
        while True:
            try:
                marked = _keep_served_weights()
                if marked:
                    print(f"[yakgrid] marked served weights kept: {marked}", flush=True)
                if WEIGHT_FETCH == "on":
                    healed = _heal_missing()
                    if healed:
                        print(f"[yakgrid] missing served weights: {healed}", flush=True)
            except Exception as e:
                print(f"[yakgrid] keep-marking served weights failed: {e}", flush=True)
            time.sleep(KEEP_WEIGHTS_EVERY_S)


    def _in_use_keys():
        models, roots = _served_here()
        return ({k for k in fetch_ledger.entries
                 if k.startswith("hf:") and k[3:].rsplit("@", 1)[0] in models}
                | {f"path:{r}" for r in roots})

    def _weights_on():
        if WEIGHT_FETCH != "on":
            raise HTTPException(403, "weight fetch is off on this host (LIVESTACK_WEIGHT_FETCH)")

    def _weights_of(unit_id: str):
        """A catalog unit's weights: ("path", root) when it declares `weights_path`, else
        ("hf", model, revision) for a Hugging Face model."""
        row = next((r for r in unit_catalog(scope="fleet")["units"] if r["unit_id"] == unit_id), None)
        if row is None:
            raise HTTPException(404, f"no catalog unit {unit_id!r}")
        a = row["identity"]["attributes"]
        if isinstance(a.get("weights_path"), str):
            return row, ("path", a["weights_path"])
        if not isinstance(a.get("model"), str) or "/" not in a["model"]:
            raise HTTPException(409, "the unit names neither a weights_path nor a Hugging Face model")
        return row, ("hf", a["model"], a.get("revision"))

    def _root_param(root: Optional[str], unit_id: Optional[str]) -> str:
        """The weights path asked for: ``root`` as given, or a catalog unit's, on this host."""
        if unit_id:
            row, spec = _weights_of(unit_id)
            # Served here, or (as a mirror) under a local node of the kind that serves it.
            kind = next((((v.get("launch") or {}).get("kind")) for v in (row.get("served_by") or {}).values()
                         if (v.get("launch") or {}).get("kind")), None)
            local = _local_root(row, spec[1], kind) if spec[0] == "path" else None
            if not local:
                raise HTTPException(404, "that unit's weights path is not on this host")
            return local
        if not root:
            raise HTTPException(400, "root or unit_id is required")
        return root

    @app.get("/yakgrid/weights/path-file")
    def weights_path_file(root: Optional[str] = None, path: str = "", unit_id: Optional[str] = None):
        by_unit = unit_id is not None
        root = _root_param(root, unit_id)
        _weights_on()
        from fastapi.responses import FileResponse
        from .weights import open_path_file
        try:
            # A unit's own path (by unit_id) is allowed: its bytes are checked by the receiver.
            return FileResponse(open_path_file(root, path, _served_here()[1] | ({root} if by_unit else set())))
        except FileNotFoundError as e:
            raise HTTPException(404, str(e))

    @app.get("/yakgrid/weights/manifest")
    def weights_manifest(model: Optional[str] = None, revision: Optional[str] = None,
                         root: Optional[str] = None, unit_id: Optional[str] = None):
        """What this host has of a model's weights (serving side of a fetch): a cached
        Hugging Face snapshot (`model`), or the files of a unit's `weights_path` (`root`),
        served only for units a node here serves."""
        _weights_on()
        from .weights import manifest, path_manifest
        if unit_id is not None:
            root = _root_param(None, unit_id)
        if root is not None:
            if root not in _served_here()[1]:
                raise HTTPException(404, "not the weights path of a unit served here")
            m = path_manifest(root)
            if m is None:
                raise HTTPException(404, "the weights path is not on this host")
            return m
        if not model:
            raise HTTPException(400, "model or root is required")
        m = manifest(model, revision) or manifest(model, revision, hub=STAGE_HUB)
        if m is None:
            raise HTTPException(404, "this host has no cached snapshot of that model")
        return m

    @app.get("/yakgrid/weights/file")
    def weights_file(model: str, revision: str, path: str):
        _weights_on()
        from fastapi.responses import FileResponse
        from .weights import open_file
        try:
            return FileResponse(open_file(model, revision, path))
        except FileNotFoundError:
            try:
                return FileResponse(open_file(model, revision, path, hub=STAGE_HUB))
            except FileNotFoundError as e:
                raise HTTPException(404, str(e))

    # STAGING FOR A PEER: download a model with THIS host's own credential into a staging cache
    # that only fetches read, so a host whose login cannot read a gated repo pulls it from here
    # and no token leaves its host (xc-tower-ubuntu 2026-12-04: its Hugging Face login had
    # expired on the gated LocateAnything-3B; zz-tower0's still read it).
    stage_jobs = FetchJobs()

    @app.post("/yakgrid/weights/stage")
    def stage_weights(payload: dict = Body(...)):
        _weights_on()
        from .weights import manifest
        model, revision = str(payload.get("model") or ""), payload.get("revision")
        if "/" not in model:
            raise HTTPException(400, "model is required (org/name)")
        if manifest(model, revision) or manifest(model, revision, hub=STAGE_HUB):
            return {"state": "done", "model": model, "revision": revision}

        def run(progress):
            from huggingface_hub import snapshot_download
            path = snapshot_download(model, revision=revision, cache_dir=str(STAGE_HUB))
            return {"path": path}
        return stage_jobs.start(f"{model}@{revision or 'main'}", run, 0)

    @app.get("/yakgrid/weights/stage")
    def stage_state(model: str, revision: Optional[str] = None):
        job = stage_jobs.jobs.get(f"{model}@{revision or 'main'}")
        if job is None:
            raise HTTPException(404, "nothing staged for that model here")
        return job

    @app.delete("/yakgrid/weights/stage")
    def stage_drop(model: str, revision: Optional[str] = None):
        _weights_on()
        import shutil as _sh
        from .weights import repo_dir
        _sh.rmtree(repo_dir(model, STAGE_HUB), ignore_errors=True)
        stage_jobs.jobs.pop(f"{model}@{revision or 'main'}", None)
        return {"dropped": True}

    heal_pending: Dict[str, str] = {}      # unit_id -> peer base a stage was asked of

    def _heal_missing():
        """A served unit whose Hugging Face snapshot is not on this host is fetched again on
        its own: from a fleet peer that has it, or else staged on a peer whose credential can
        read it, fetched from there, and the staging dropped (OpenSpec 3.4b)."""
        from .weights import snapshot
        started = []
        bases = [(e.split("=", 1)[1] if "=" in e else e).rstrip("/") for e in broker.link_peers]
        for r in (broker.catalog.view() if getattr(broker, "catalog", None) else []):
            if not any(v.get("host") == broker.host_id for v in (r.get("served_by") or {}).values()):
                continue
            a = (r.get("identity") or {}).get("attributes") or {}
            model, revision = a.get("model"), a.get("revision")
            if not isinstance(model, str) or "/" not in model or isinstance(a.get("weights_path"), str):
                continue
            if not revision:
                # A model id with no pinned revision names what a unit IS, not what it loads:
                # inkling_mini says thinkingmachines/Inkling-2-Mini and loads a local gguf. Staging
                # that repo would pull tens of GB nobody uses. Only a pinned revision is fetched.
                continue
            uid = r["unit_id"]
            job = fetch_jobs.jobs.get(uid)
            if snapshot(model, revision) is not None:
                peer = heal_pending.pop(uid, None)
                if peer and job and job.get("state") == "done":
                    try:
                        _delete_json(f"{peer}/yakgrid/weights/stage?model={urllib.parse.quote(model)}"
                                     + (f"&revision={revision}" if revision else ""))
                    except Exception:
                        pass
                continue
            if job and job.get("state") == "running":
                continue
            q = f"model={urllib.parse.quote(model)}" + (f"&revision={revision}" if revision else "")
            source = None
            for base in bases:
                try:
                    _http_json(f"{base}/yakgrid/weights/manifest?{q}", timeout=30)
                    source = base
                    break
                except Exception:
                    continue
            if source:
                try:
                    out = _start_fetch(uid, {"from": source})
                    started.append((model, source, out.get("started")))
                except HTTPException as e:
                    started.append((model, source, e.detail))
                continue
            if uid in heal_pending:
                continue                      # a peer is staging it; fetch once it has it
            for base in bases:
                try:
                    _post_json(f"{base}/yakgrid/weights/stage",
                               {"model": model, "revision": revision}, timeout=30)
                    heal_pending[uid] = base
                    started.append((model, base, "staging"))
                    break
                except Exception:
                    continue
        return started

    app.state.heal_missing = _heal_missing          # driven by the keep loop; tests call it
    if getattr(broker, "catalog", None) is not None and KEEP_WEIGHTS_EVERY_S > 0:
        _threading.Thread(target=_keep_loop, daemon=True, name="keep-served-weights").start()

    @app.post("/yakgrid/units/{unit_id}/fetch")
    def fetch_weights(unit_id: str, payload: dict = Body(...)):
        """Fetch a catalog unit's weights to THIS host from host ``from`` (a linked host's
        name or a broker URL), verified blob by blob (fleet placement increment 5). Refused
        when off, when the source has no snapshot, or when it would leave less than
        LIVESTACK_WEIGHT_FETCH_MIN_FREE_GB of disk. Runs in the background:
        GET the same path for its state."""
        _weights_on()
        return _start_fetch(unit_id, payload)

    def _start_fetch(unit_id: str, payload: dict):
        from .weights import (disk_room, fetch, fetch_path, manifest as local_manifest,
                              path_manifest as local_path_manifest, repo_dir)
        row, spec = _weights_of(unit_id)
        source = str(payload.get("from") or "")
        bases = {}
        for entry in broker.link_peers:
            named, base = (entry.split("=", 1) if "=" in entry else (None, entry))
            bases[named or base] = base.rstrip("/")
        base = bases.get(source) or (source if source.startswith("http") else None)
        if not base:
            raise HTTPException(400, f"unknown source host {source!r}")
        # Nearer copies to pull the bytes from (`via`): each file is checked against the
        # manifest of `from`, so any host with the same bytes will do.
        mirrors = []
        for v in payload.get("via") or []:
            mb = bases.get(str(v)) or (str(v) if str(v).startswith("http") else None)
            if not mb:
                raise HTTPException(400, f"unknown mirror host {v!r}")
            mirrors.append(mb)
        if spec[0] == "path":
            # Where the weights go here: the same path, or (relative) under a local node of
            # the kind that serves the unit at the source.
            kind = next((((v.get("launch") or {}).get("kind")) for v in (row.get("served_by") or {}).values()
                         if (v.get("launch") or {}).get("kind")), None)
            root = _local_root(row, spec[1], kind)
            if not root:
                return {"started": False, "refusal": f"{spec[1]} is relative to a {kind or 'worker'} "
                                                     f"node's directory, and no such node runs here"}
            q = f"unit_id={unit_id}"
        else:
            model, revision = spec[1], spec[2]
            q = f"model={urllib.parse.quote(model)}" + (f"&revision={revision}" if revision else "")
        try:
            m = _http_json(f"{base}/yakgrid/weights/manifest?{q}", timeout=600)
        except Exception as e:
            raise HTTPException(502, f"source has no manifest: {e}"[:300])
        if spec[0] == "path":
            mine = {(f["path"], f["sha256"]) for f in ((local_path_manifest(root) or {}).get("files") or [])}
            need = sum(f["size"] for f in m["files"] if (f["path"], f["sha256"]) not in mine)
            key, where, created = f"path:{root}", root, not os.path.exists(root)
            what = root
        else:
            have = {f["blob"] for f in ((local_manifest(model, m["revision"]) or {}).get("files") or [])}
            need = sum(f["size"] for f in m["files"] if f["blob"] not in have)
            where = str(repo_dir(model))
            key, created = f"hf:{model}@{m['revision']}", not os.path.exists(where)
            what = f"{model}@{m['revision'][:12]}"
        room = disk_room()
        evicted = []
        if room - need < WEIGHT_FETCH_MIN_FREE:
            # The weight cache: free room by evicting what earlier fetches put here, least
            # recently served first, never the weights of a unit a node here serves.
            in_use = _in_use_keys()
            fetch_ledger.touch(in_use)
            victims = fetch_ledger.victims(WEIGHT_FETCH_MIN_FREE - (room - need), in_use | {key})
            if not victims:
                return {"started": False, "refusal": f"{need / 1e9:.1f} GB to fetch would leave "
                                                     f"{(room - need) / 1e9:.1f} GB free "
                                                     f"(minimum {WEIGHT_FETCH_MIN_FREE / 1e9:.0f} GB), "
                                                     f"and no fetched weights here are free to evict"}
            for v in victims:
                print(f"[weights] evicting {v} (least recently served) for {what}", flush=True)
                fetch_ledger.evict(v)
                evicted.append(v)
        print(f"[weights] fetching {what} from {source}: {need / 1e9:.2f} GB", flush=True)

        if created:
            # Recorded when the fetch STARTS: a cut fetch leaves the path behind, and the
            # fetch that resumes it must still know it was a fetch's (zz-leaky 2026-12-03:
            # the resumed qwen fetch found the path existing and recorded nothing).
            fetch_ledger.record(key, where, m["bytes"])

        def run(progress):
            return (fetch_path(base, root, m["files"], progress=progress, unit_id=unit_id,
                               mirrors=mirrors)
                    if spec[0] == "path"
                    else fetch(base, model, m["revision"], m["files"], progress=progress,
                               mirrors=mirrors))
        job = fetch_jobs.start(unit_id, run, need)
        return {"started": True, "weights": what, "evicted": evicted, **job}

    @app.get("/yakgrid/units/{unit_id}/fetch")
    def fetch_state(unit_id: str):
        job = fetch_jobs.jobs.get(unit_id)
        if job is None:
            raise HTTPException(404, "no fetch for that unit since this broker started")
        return job

    @app.post("/yakgrid/units/{unit_id}/place")
    def place_here(unit_id: str, payload: dict = Body(default={})):
        """A PLACEMENT INTENT for this host (fleet placement increment 4): make catalog unit
        ``unit_id`` resident here, decided by this host's own planner. Refused, with the
        planner's reason, when it cannot (no room it may make, a floor, a lease) or when
        this host does not serve the unit at all (its weights are not here; fetching them
        is a later increment). The unit is not held: it stays resident under the usual rules."""
        rows = {r["unit_id"]: r for r in (broker.catalog.view() if broker.catalog else [])}
        row = rows.get(unit_id)
        here = sorted({v["kind"] for v in (row or {}).get("served_by", {}).values()
                       if v.get("host") == broker.host_id})
        if row is None or not here:
            if not_ready_yet("unknown kind"):
                return {"placed": False, "host": broker.host_id, **starting("unit not seen yet")}
            return {"placed": False, "host": broker.host_id,
                    "refusal": "this host does not serve the unit (its weights are not here)"}
        owner = str(payload.get("owner") or "fleet-placement")
        req = Request(id=f"place-{unit_id}-{int(time.monotonic() * 1000)}", kind=here[0],
                      owner=f"placement:{owner}", created_at=time.monotonic(),
                      wait_budget_s=float(payload.get("wait_s") or 0) or None)
        p = broker.plan_and_apply([req], state["last_evicted_at"])
        grant = next((g for g in p.of(Grant) if g.request_id == req.id), None)
        if grant is None:
            why = next((d.reason for d in p.of(Defer) if d.request_id == req.id),
                       "the planner placed nothing")
            if not_ready_yet(why):
                return {"placed": False, "host": broker.host_id, "kind": here[0], **starting(why)}
            print(f"[placement] {here[0]} refused here: {why}", flush=True)
            return {"placed": False, "host": broker.host_id, "kind": here[0], "refusal": why}
        print(f"[placement] {here[0]} placed here on {grant.devices or (grant.device_id,)}", flush=True)
        return {"placed": True, "host": broker.host_id, "kind": here[0],
                "devices": list(grant.devices or (grant.device_id,)),
                "loaded": any(ld.kind == here[0] for ld in p.of(Load))}

    @app.post("/yakgrid/placement/place")
    def place_in_fleet(payload: dict = Body(...)):
        """Place a catalog unit in the fleet (fleet placement increment 4): rank the hosts
        (`/yakgrid/placement`), send the intent to the best, and on its refusal to the next.
        Acts only with LIVESTACK_FLEET_PLACEMENT=on; otherwise it reports the ranking and
        places nothing."""
        unit_id = str(payload.get("unit_id") or "")
        ranking = placement_dry_run(unit_id)
        if FLEET_PLACEMENT != "on":
            return {"placed": False, "dry_run": True, "ranked": ranking["ranked"],
                    "refusal": "fleet placement is in dry run (LIVESTACK_FLEET_PLACEMENT)"}
        tried = []
        bases = {broker.host_id: None}
        for entry in broker.link_peers:
            named, base = (entry.split("=", 1) if "=" in entry else (None, entry))
            bases[named or base] = base.rstrip("/")
        for cand in [c for c in ranking["ranked"] if c["fits"]]:
            host = cand["host"]
            if cand.get("weights_missing"):
                # Its node serves the unit but its weights are not there (OpenSpec 3.3): have it
                # fetch them from a host that has them, and place elsewhere meanwhile.
                source = next(iter(cand.get("weights_from") or []), None)
                body = {"from": source}
                try:
                    answer = (_start_fetch(unit_id, body) if host == broker.host_id
                              else _post_json(f"{bases[host]}/yakgrid/units/{unit_id}/fetch", body))
                    tried.append({"placed": False, "host": host, "fetching_from": source,
                                  "fetch": answer})
                except Exception as e:
                    tried.append({"placed": False, "host": host,
                                  "refusal": f"weights missing; fetch from {source} failed: {e}"[:200]})
                continue
            body = {"owner": payload.get("owner"), "wait_s": payload.get("wait_s")}
            try:
                answer = (place_here(unit_id, body) if bases.get(host, "") is None and host == broker.host_id
                          else _post_json(f"{bases[host]}/yakgrid/units/{unit_id}/place", body))
            except Exception as e:
                gap = _fleet_gap(host, e)
                answer = {"placed": False, "host": host, "gap": gap["gap"],
                          "refusal": f"{gap['gap']}: {gap['error']}"[:200]}
            tried.append(answer)
            if answer.get("placed"):
                return {"placed": True, "host": host, "answer": answer, "tried": tried}
        return {"placed": False, "tried": tried,
                "refusal": "no host took it" if tried else "no host fits it now"}

    fleet_gaps_logged = set()

    def _fleet_gap(host, e):
        """A linked broker this host cannot see through, NAMED: `old-build` when it answers
        404 (a build before the fleet endpoints, e.g. zz-tower0 and xc-mac-studio on
        2026-12-02), `unreachable` otherwise. Logged once per host and kind, and returned in
        every fleet view's `unreachable`, so a partial fleet view never reads as the fleet."""
        old = getattr(e, "code", None) == 404
        gap = {"host": host, "gap": "old-build" if old else "unreachable",
               "error": ("its broker predates the fleet endpoints (HTTP 404); upgrade it"
                         if old else str(e)[:200])}
        if (host, gap["gap"]) not in fleet_gaps_logged:
            fleet_gaps_logged.add((host, gap["gap"]))
            print(f"[fleet] view gap: {host} {gap['gap']}: {gap['error']}", flush=True)
        return gap

    @app.get("/yakgrid/placement")
    def placement_dry_run(unit_id: str):
        """DRY RUN (fleet placement increment 3): where catalog unit ``unit_id`` could be placed
        in the fleet, ranked, with why each host can or cannot take it. Nothing is placed."""
        from .fleet_placement import load_reservations, rank
        units = unit_catalog(scope="fleet")
        row = next((r for r in units["units"] if r["unit_id"] == unit_id), None)
        if row is None:
            raise HTTPException(404, f"no catalog unit {unit_id!r}")
        caps = capacity(scope="fleet")
        ranked = rank(row, caps["adverts"], getattr(broker, "link_ms", {}) or {}, load_reservations())
        print(f"[placement] dry run for {row['names']}: "
              + ", ".join(f"{e['host']}={'fits ' + str(e['cost_s']) + 's' if e['fits'] else 'no'}"
                          for e in ranked), flush=True)
        return {"dry_run": True, "unit": row, "ranked": ranked,
                "unreachable": caps["unreachable"]}

    def _weights_here():
        """The weight cache's contents, for the advert (OpenSpec 3.2): every unit a node here
        serves that declares its weights (a weights_path, or a Hugging Face model at a pinned
        revision), with whether they are on this host now. The ranker reads it (3.3): a host
        whose node serves the unit but lacks its weights is fetched to, from one that has them."""
        from .weights import snapshot
        out = []
        for r in (broker.catalog.view() if getattr(broker, "catalog", None) else []):
            if not any(v.get("host") == broker.host_id for v in (r.get("served_by") or {}).values()):
                continue
            a = (r.get("identity") or {}).get("attributes") or {}
            if isinstance(a.get("weights_path"), str):
                root = _local_root(r, a["weights_path"])
                key, present = f"path:{a['weights_path']}", bool(root and os.path.exists(root))
            elif isinstance(a.get("model"), str) and "/" in a["model"] and a.get("revision"):
                key = f"hf:{a['model']}@{a['revision']}"
                present = snapshot(a["model"], a["revision"]) is not None
            else:
                continue
            out.append({"unit_id": r["unit_id"], "names": r.get("names") or [], "weights": key,
                        "present": present})
        return out

    def _host_gone(named: Optional[str]) -> Optional[str]:
        """Why not to call ``named``: it was found unreachable or its broker down. (A host in repair
        that answers is still asked: it says itself that it is out.)"""
        if not named or not hasattr(broker, "faults") or (broker.reach.get(named) or {}).get("how") == "ok":
            return None
        return broker.faults.out(f"host:{named}") or broker.faults.out(f"service:{named}/yakgrid-broker")

    def _marked(ad: dict) -> dict:
        """What this broker knows to be out, written on another host's advert. A broker of a release
        before the fault record (zz-tower0 stays on one) cannot say that somebody claimed its host."""
        if not hasattr(broker, "faults"):
            return ad
        # Its own word about its own cards has just been read; what it said earlier does not count.
        ad["out"] = ad.get("out") or broker.faults.out(f"host:{ad.get('host')}")
        for card in ad.get("cards") or []:
            if not card.get("out"):
                why = broker.faults.out(f"device:{card['device']}")
                if why:
                    card.update(out=why, returns=broker.faults.comes_back(f"device:{card['device']}"))
        return ad

    @app.get("/yakgrid/capacity")
    def capacity(scope: str = "host"):
        """What each host could take (READ-ONLY; fleet placement increment 2): cards with the
        ledger's placed/held/foreign/free, host RAM, engines, residents. `scope=fleet` adds
        every linked host broker's advert; nothing is placed from it."""
        mine = broker.capacity_advert()
        mine["weights"] = _weights_here()
        if scope != "fleet":
            return mine
        adverts, unreachable = [mine], []
        for entry in broker.link_peers:
            named, base = (entry.split("=", 1) if "=" in entry else (None, entry))
            gone = _host_gone(named)
            if gone:            # each dead host would cost every plan its whole timeout
                unreachable.append({"host": named, "gap": "out-of-service", "error": gone})
                continue
            try:
                adverts.append(_marked(_http_json(base.rstrip("/") + "/yakgrid/capacity", timeout=5)))
            except Exception as e:
                unreachable.append(_fleet_gap(named or base, e))
        return {"scope": "fleet", "adverts": adverts, "unreachable": unreachable}

    def _known_gpus() -> Optional[dict]:
        """The cards the watch has seen, without the ones out of service: asking the driver again
        for each plan would open a crashed card each time. None: no watch, ask the driver."""
        if getattr(broker, "fault_watch", None) is None or not broker.faults.cards:
            return None
        return {d.rsplit("/", 1)[-1]: c["uuid"] for d, c in broker.faults.cards.items()
                if not broker.faults.out(f"device:{d}") or broker.faults.comes_back(f"device:{d}")}

    @app.post("/yakgrid/gpu/facts")
    def gpu_facts(payload: dict = Body(...)):
        """This host's OS, architecture, CPUs, free disk, and whether the asked paths exist."""
        from .gpu_need import host_facts, validate
        try:
            paths = validate({"vram_gib": 1, "paths": payload.get("paths") or []})["paths"]
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"host": broker.host_id, **host_facts(paths, _known_gpus())}

    @app.post("/yakgrid/gpu/share")
    def gpu_share(payload: dict = Body(...), authorization: str = Header(None)):
        """Part of a card for a small program, beside what is resident: `{device_id, owner,
        vram_bytes}`. Granted or refused at once with the reason; nothing is evicted."""
        claim = _share_claim(payload)
        principals = getattr(broker, "fleet_principals", None)
        if principals is not None:
            from .fleet_auth import AuthError, authenticate
            try:
                claim["owner"], _ = authenticate(principals, authorization, claim["owner"])
            except AuthError as e:
                raise HTTPException(e.status, e.detail)
        fence = drain_store.fence_for("")
        if fence is not None and fence["scope"] == "broker" and not fence.get("restart_id"):
            return _fenced(fence, claim["owner"])
        try:
            return broker.share_card(claim["device_id"], claim["owner"], claim["vram_bytes"], _share_ttl(payload))
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.post("/yakgrid/gpu/plan")
    def gpu_plan(payload: dict = Body(...)):
        """Which card should a raw GPU job take? (READ-ONLY.) The caller states a need
        (`gpu_need.NEED_KEYS`) and its owner, never a host; every card comes back with a
        verdict. `gpu_run` takes the lease on the chosen one."""
        from .fleet_placement import load_reservations
        from .gpu_need import host_facts, rank, validate
        owner = payload.get("owner")
        if not isinstance(owner, str) or not owner:
            raise HTTPException(400, "owner required")
        try:
            need = validate(payload.get("need"))
        except ValueError as e:
            raise HTTPException(400, str(e))
        capability = payload.get("capability")
        if capability is not None and (not isinstance(capability, str) or not capability):
            raise HTTPException(400, "capability must be a name")
        rev = getattr(broker, "fault_rev", 0)       # before looking: a change meanwhile wakes the caller at once
        caps = capacity(scope="fleet")
        silent = {g["host"] for g in caps["unreachable"]}
        facts, bases = {broker.host_id: host_facts(need["paths"], _known_gpus())}, {broker.host_id: None}
        gaps = list(caps["unreachable"])
        for entry in broker.link_peers:
            named, base = (entry.split("=", 1) if "=" in entry else (None, entry))
            base = base.rstrip("/")
            if _host_gone(named) or named in silent:
                continue                # already named among the gaps by `capacity`
            try:
                got = _post_json(base + "/yakgrid/gpu/facts", {"paths": need["paths"]})
                facts[got["host"]], bases[got["host"]] = got, base
            except Exception as e:
                gaps.append(_fleet_gap(named or base, e))
        ranked = rank(need, caps["adverts"], facts, owner, load_reservations(),
                      share=payload.get("share") is True, capability=capability)
        best = next((r for r in ranked if r["fits"]), None)
        for row in ranked:
            if row["fits"]:
                row.update(broker=bases.get(row["host"]), runner=facts[row["host"]]["runner"])
        print(f"[gpu] plan for {owner}: " + (f"{best['device']} evicts={best['evicts']}" if best
              else "no card fits now"), flush=True)
        return {"rev": rev, "need": need, "owner": owner, "capability": capability, "chosen": best, "ranked": ranked, "unreachable": gaps}

    @app.post("/yakgrid/units")
    def declare_unit(payload: dict = Body(...), authorization: str = Header(None)):
        """Declare a unit (openspec 3.1): {names, attributes (with class), engine,
        engine_rev, footprint, max_devices, launch, requires_host}. Listed at once, served by
        no node until one starts it; nothing is placed or loaded by declaring."""
        if broker.catalog is None:
            raise HTTPException(409, "this broker keeps no unit catalog")
        try:
            return broker.catalog.declare(payload, by=str(payload.get("by") or ""))
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.delete("/yakgrid/units/{unit_id}")
    def retire_unit(unit_id: str, node: str = ""):
        """Retire a unit from this host's catalog (stop the node serving it first). 2026-12-04:
        the Real-ESRGAN upscaler on xc-tower-ubuntu had no callers and was retired; without
        this its rows stayed and catalog_node regenerated its unit file.
        ``?node=<url>`` removes only that node; the unit stays with the nodes that are left."""
        if broker.catalog is None:
            raise HTTPException(409, "this broker keeps no unit catalog")
        if node:
            if not broker.catalog.retire_node(unit_id, node):
                raise HTTPException(404, f"unit {unit_id} is not served by {node} in this catalog")
            return {"retired": unit_id, "node": node}
        if not broker.catalog.retire(unit_id):
            raise HTTPException(404, f"no unit {unit_id} in this catalog")
        return {"retired": unit_id}

    @app.get("/yakgrid/units")
    def unit_catalog(scope: str = "host"):
        """The unit catalog (READ-ONLY; fleet placement increment 1): every unit by what it
        IS (`unit_catalog.identity_of`), where it is served and its largest footprint seen.
        `scope=fleet` merges every linked host broker's catalog; nothing is placed."""
        from .unit_catalog import merge
        mine = broker.catalog.view() if broker.catalog is not None else []
        if scope != "fleet":
            return {"scope": "host", "host": broker.host_id, "units": mine}
        catalogs, hosts, unreachable = [mine], [broker.host_id], []
        for entry in broker.link_peers:
            named, base = (entry.split("=", 1) if "=" in entry else (None, entry))
            try:
                doc = _http_json(base.rstrip("/") + "/yakgrid/units", timeout=5)
                catalogs.append(doc.get("units") or [])
                hosts.append(doc.get("host") or named or base)
            except Exception as e:
                unreachable.append(_fleet_gap(named or base, e))
        return {"scope": "fleet", "hosts": hosts, "unreachable": unreachable,
                "units": merge(catalogs)}

    @app.get("/yakgrid/ledger")
    def reservation_ledger():
        """The reservation ledger (`reservations.py`): loads still arriving and what
        they reserve, evictions not yet released, the foreign tenant on each card,
        measured load times, and the discrepancy events. Read-only."""
        return broker.reservations.view()

    @app.get("/fleet")
    def fleet():
        """The whole-fleet view: every node the broker knows, grouped by host,
        with membership state, measured probe distance, readiness and load.

        An absence is a ROW, never a gap — a peer that cannot be read still
        appears with its state, its age and its last error. A view that omits
        what it cannot reach can only report health, which is not what anyone
        opens it to find out.
        """
        checking_startup = startup_inventory.pending
        if not broker.ensure_first_inventory():
            raise HTTPException(status_code=503, detail="fleet_inventory_pending")
        view = broker.fleet_view()
        # The elastic pools in force and the operations outstanding, beside the
        # machines that exist. A reader asking "why did nothing burst?" needs to
        # see that NO pool is configured, and one asking "what is this instance
        # doing on my bill?" needs to see the operation that created it —
        # neither is answerable from a list of nodes.
        pools = getattr(broker, "fleet_pools", ())
        view["pools"] = [
            {"id": p.id, "provider": p.provider, "tier": p.tier.name,
             "region": p.region, "instance_type": p.instance_type,
             "cost_per_hour": p.cost_per_hour, "max_instances": p.max_instances,
             "kinds": list(p.kinds),
             "adapter": p.provider in getattr(broker, "fleet_providers", {})}
            for p in pools]
        demand = getattr(broker, "fleet_demand", None)
        if demand is not None:
            # What the fleet was asked for and could not give, still inside its
            # TTL. Reported because "nothing bursts" and "nothing was asked for"
            # are opposite problems that look identical in a plan.
            view["demand"] = demand.snapshot()
        store = getattr(broker, "operation_store", None)
        if store is not None:
            active = store.active()
            view["operations"] = {
                "active": [op.to_dict() for op in active],
                # Reported rather than discovered. An operation whose ledger
                # write failed still applied, and the gap in the audit trail is
                # a fact an operator has to be able to see without grepping.
                "observability_degraded": [op.operation_id for op in active
                                           if op.observability_degraded],
                "store": store.path,
            }
        runtime = getattr(broker, "policy_runtime", None)
        if runtime is not None:
            # The target-choice policy's state, and what is wrong with it. This
            # broker has no subsystem-health mechanism, so the degradations are
            # listed here (scheduler-policy-routine design §7): running on
            # defaults, native/reference disagreement, a refused artifact, a
            # missing native module, a record stream dropping or unavailable.
            view["policy"] = runtime.status()
            view["degraded"] = list(view["policy"]["degraded"])
        if checking_startup:
            missing = startup_inventory.inspect(view)
            if missing:
                raise HTTPException(
                    status_code=503,
                    detail={"reason": "fleet_registration_pending", "missing_classes": missing},
                    headers={"Retry-After": "1"})
        return view

    @app.get("/fleet/rank")
    def fleet_rank(kind: str, vantage: str = "direct", via: str = None,
                   region: str = None, regions: str = None,
                   require: str = None,
                   prefer: str = None,
                   allow_unknown_region: bool = False, ttl_s: float = 60.0,
                   authorization: str = Header(None)):
        """Where should a `kind` request START, from this vantage.

        Advisory, and bounded: the response carries `generated_at` and `ttl_s`,
        and a consumer must DISCARD past the TTL rather than downgrade — a stale
        ranking is worse than none, because none falls back to a working default
        while stale looks authoritative. A wrong first guess costs one hop; the
        client picker still probes and fails over.

        `require=` is the same idea for capability: `require=voice:3240e99…`
        keeps only the nodes that ADVERTISE that voice. It is what lets a
        caller ask for "a polytts in North America that has this voice" in one
        request, instead of resolving a host and then discovering the voice is
        on the other one. A node that advertises nothing is not a match — a
        server that cannot say it has the voice cannot be sent the request.

        **The broker still does not DECIDE region; it will APPLY one it is
        handed.** Those are different things and the difference is the whole
        design. `region=` remains the asker's own region, recorded and never
        applied, so a ledger row can be read later. `regions=` is a policy the
        CALLER states in the request — "only these" — and the broker filters
        with it, reporting every exclusion and why.

        Filtering here rather than in each caller is not the broker taking the
        policy over: the answer is a function of the request, and it changes
        the moment the request does. What it buys is one implementation of the
        rule instead of one per language — the alternative is a TypeScript
        consumer reimplementing "which hosts are North American" as a literal
        list, which is exactly the second place to be wrong that this design
        exists to avoid.
        """
        from .fleet_rank import rank as _rank
        from .preferences import PreferenceError, parse_preferences
        try:
            preferences = parse_preferences(prefer)
        except PreferenceError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        wanted = [r.strip().lower() for r in (regions or "").split(",") if r.strip()]
        # Region is a policy on ELIGIBILITY and is applied inside the ranker,
        # before warm/cold: filtered afterwards, a warm node in a refused region
        # had already suppressed the cold one in an allowed region.
        result = _rank(broker.fleet_view(), kind, vantage=via or vantage,
                       ttl_s=ttl_s, prefer=preferences, allow_regions=wanted,
                       allow_unknown_region=allow_unknown_region)
        # `region` is RECORDED, never applied. It is the asker's region as the
        # emitter knew it, which is what makes a ledger record readable later —
        # but WHERE the work may run is `regions`, below.
        result["asker_region"] = region
        # WHO asked, when they said: a read stays open without a credential,
        # but a VALID one is recorded on the ledger row beside the owner, so a
        # retrospective can tell "the hub, looking" from "nobody, looking".
        # Reads never refuse over a bad token — that is what the write
        # endpoints are for.
        result["principal"] = _read_principal(broker, authorization)

        if wanted:
            from .fleet_rank import REGION_FILTERED
            rejected = [{"target_id": c.target_id, "why": c.reason[len(REGION_FILTERED):]}
                        for c in result["candidates"]
                        if c.reason.startswith(REGION_FILTERED)]
            result["region_policy"] = {"allow": wanted,
                                       "allow_unknown": bool(allow_unknown_region),
                                       "rejected": rejected}
            if not result["targets"]:
                result["reason"] = (
                    f"no {kind} target in {'/'.join(wanted)}: "
                    + "; ".join(f"{r['target_id']} ({r['why']})" for r in rejected[:4])
                ) or f"no {kind} target in {'/'.join(wanted)}"

        # Capability AFTER region, so the reason names the rule that actually
        # emptied the list. Run first, it emptied `targets` and the region
        # filter then overwrote its message with "no polytts target in na" —
        # true, and not why.
        from .client import capable_targets, parse_requirements
        requirements = parse_requirements(require)
        if requirements:
            kept, rejected = capable_targets(result, requirements)
            result["targets"] = kept
            result["capability_policy"] = {"require": requirements, "rejected": rejected}
            result["chosen"] = kept[0]["target_id"] if kept else None
            if not kept and rejected:
                need = ", ".join(f"{k}={v}" for k, v in requirements.items())
                result["reason"] = (
                    f"no {kind} target advertising {need}: "
                    + "; ".join(f"{r['target_id']} ({r['why']})" for r in rejected[:4]))

        broker.emit_rank(result)
        return {k: v for k, v in result.items() if k != "candidates"}

    @app.post("/fleet/admit")
    def fleet_admit(payload: dict = Body(...), authorization: str = Header(None)):
        """Throw a task at the fleet: "where should this run?"

        The answer names a HOST and a NODE, and stops there. Whether the unit is
        resident on that node, and whether loading it would evict something,
        stays with that host's own broker — the caller's request to the node
        triggers its `manager.ensure` -> its host broker's `/admit`, exactly as
        today. Two brains, unchanged: a fleet broker that reached into a host's
        residency would be the second master this design exists not to have.

        The grant carries a `lease_id`. The caller heartbeats it and releases it;
        a dead caller's lease expires on `LIVESTACK_LEASE_TTL_S`, because a
        client that crashed cannot be relied on to hand capacity back.
        """
        from .fleet_admit import admit as _admit
        from .fleet_auth import AuthError, authenticate
        from .ledger import new_decision_id
        kind = payload.get("kind")
        if not kind:
            raise HTTPException(400, "'kind' required")
        # WHO, before anything else. The quota is worth exactly what `owner` is
        # worth, and until this existed `owner` was a string in the body of an
        # unauthenticated POST — an account raised its own ceiling by renaming
        # itself. The credential decides; the body is consulted only for a
        # principal that was granted the right to delegate, and only inside its
        # prefix.
        principals = getattr(broker, "fleet_principals", None)
        if principals is not None:
            try:
                owner, principal = authenticate(
                    principals, authorization, payload.get("owner"))
            except AuthError as e:
                raise HTTPException(e.status, e.detail)
        else:
            # Auth not configured. Today's behaviour, and the startup line and
            # GET /fleet both say so — because a quota over an unauthenticated
            # owner is decorative, and that has to be visible rather than
            # discovered.
            owner, principal = (payload.get("owner", "consumer"), None)
        est = (payload.get("estimate") or {}).get("duration_s", 60.0)
        # WHERE the work may run, stated by the caller and APPLIED here — the
        # same policy shape `GET /fleet/rank?regions=` accepts. Filtering
        # before scheduling (not scoring after) is what guarantees the answer
        # never places outside the policy: a region the caller refused cannot
        # win, place second and get chosen by default, or appear in the
        # granted target. `/fleet/rank` already moved callers onto this
        # contract; admission silently dropping the guarantee on the way in
        # was the gap (see `_plans/fleet-caller-identity.md`, requirement
        # "Region policy holds on the admission path").
        view = broker.fleet_view()
        wanted = [r.strip().lower()
                  for r in str(payload.get("regions") or "").split(",") if r.strip()]
        allow_unknown = bool(payload.get("allow_unknown_region"))
        region_policy = None
        if wanted:
            from .client import eligible_targets
            # eligible_targets speaks the ranker's row shape: one row per node
            # with its declared region. Unknown region is excluded unless the
            # caller explicitly allows it — silence is not a match.
            rows = [{"target_id": facade_id(n.get("peer", "")),
                     "region": n.get("region")}
                    for h in (view.get("hosts") or {}).values()
                    for n in (h.get("nodes") or [])]
            kept, rejected = eligible_targets(
                {"targets": rows}, allow_regions=set(wanted),
                allow_unknown_region=allow_unknown)
            kept_ids = {r["target_id"] for r in kept}
            # Filter into a COPY: the view belongs to the broker, and the
            # next caller (or the same caller retrying) must see the fleet
            # as it is, not as the last request's policy left it.
            view = {
                **view,
                "hosts": {
                    host_id: {**h, "nodes": [
                        n for n in (h.get("nodes") or [])
                        if facade_id(n.get("peer", "")) in kept_ids]}
                    for host_id, h in (view.get("hosts") or {}).items()
                },
            }
            region_policy = {"allow": wanted,
                             "allow_unknown": allow_unknown,
                             "rejected": rejected}
        # Minted BEFORE deciding: it seeds exploration (Jingway design §5.1),
        # and it is the join key from this admit's ledger record to its policy
        # decision, its lease, and the lease's outcome.
        decision_id = new_decision_id()
        runtime = getattr(broker, "policy_runtime", None)
        result = _admit(
            view, kind=kind,
            # From the broker's own lease ledger, expired entries dropped
            # first — a quota computed over leases nobody heartbeats would turn
            # one caller's crash into an outage that outlives it.
            usage=broker.owner_usage(),
            sla=payload.get("sla", "normal"),
            owner=owner,
            selector=payload.get("selector") or {},
            requires=payload.get("requires") or {},
            locality_host=payload.get("locality_host"),
            vantage=payload.get("via") or payload.get("vantage") or "direct",
            estimate_s=float(est),
            policy=getattr(broker, "fleet_policy", None),
            runtime=runtime, decision_id=decision_id,
        )
        decision = result.pop("policy_decision", None)
        pointer = None
        if runtime is not None:
            # Only a committed choice is recorded; a refusal (no target, or a
            # quota refusal, which never reached the choice) is only counted.
            runtime.record_decision(decision, principal=(
                principal.name if principal else None))
            if (runtime.recorder is not None and decision is not None
                    and decision.get("chosen") is not None):
                # The ledger's pointer into the policy stream. Absent when the
                # stream is unavailable, so it never names a record that was
                # never written (a dropped one is counted as a gap instead).
                pointer = {"decision_id": decision_id,
                           "artifact_version": decision["artifact_version"],
                           "chosen": decision["chosen"],
                           "explored": bool(decision["explored"])}
        if region_policy is not None:
            result["region_policy"] = region_policy
            if (not result.get("granted")
                    and result.get("refused") != "account_quota"
                    and region_policy["rejected"]):
                # A refusal names the excluded targets, the same sentence
                # /fleet/rank uses: "no llm target in na: http://cn (region
                # cn, wanted na)". A caller must be able to tell "the fleet
                # has no room" from "the room exists and your policy refused
                # it" — those want opposite responses.
                result["reason"] = (
                    f"no {kind} target in {'/'.join(region_policy['allow'])}: "
                    + "; ".join(f"{r['target_id']} ({r['why']})"
                                for r in region_policy["rejected"][:4]))
        request = {"owner": owner,
                   # The principal is recorded BESIDE the owner, not instead of
                   # it: "the hub, acting for acct_x" and "acct_x itself" are
                   # different facts, and a retrospective that cannot tell them
                   # apart cannot answer who actually spent the capacity.
                   "principal": principal.name if principal else None,
                   "sla": payload.get("sla", "normal"),
                   "vantage": result.get("vantage"),
                   "selector": payload.get("selector") or {},
                   "locality_host": payload.get("locality_host"),
                   # The region policy in force and every row it rejected, so
                   # the admit record shows the placement the policy forbade
                   # beside the one it allowed — the same shape /fleet/rank
                   # records.
                   "region_policy": region_policy}
        # UNMET DEMAND. Recorded only for a capacity refusal: an account at its
        # ceiling does not need a bigger fleet, and renting one would not admit
        # its next job either. See `fleet_demand` for why this is a decaying
        # signal rather than a queue.
        demand = getattr(broker, "fleet_demand", None)
        if (demand is not None and not result.get("granted")
                and result.get("refused") != "account_quota"):
            demand.record(
                kind=kind, owner=owner, sla=payload.get("sla", "normal"),
                regions=wanted, selector=payload.get("selector") or {},
                est_duration_s=float(est),
                reason=result.get("reason") or "")
        if result.get("refused") == "account_quota":
            # 429, not 200-with-no-target: an account at its ceiling is a
            # different answer from a full fleet, and a caller that cannot tell
            # them apart retries forever against a fleet that will never say yes.
            broker.emit_admit(result, request)
            raise HTTPException(429, result.get("reason") or "account quota")
        lease_id = None
        target = result.get("target")
        if target:
            record_admitted = getattr(broker, "record_admitted", None)
            if callable(record_admitted):
                record_admitted(kind)
            # The ledger is bookkeeping and the grant is the product: a checkout
            # failure must not void an answer the caller already has.
            try:
                lease_id = broker.hosted_checkout(
                    target["target_id"], kind, request["owner"],
                    decision_id=decision_id if pointer else None)
            except Exception as e:
                print(f"[yakgrid] fleet lease checkout failed: {e}", flush=True)
        if pointer is not None:
            broker.emit_admit(result, request, lease_id, policy=pointer)
        else:
            broker.emit_admit(result, request, lease_id)
        out = {k: v for k, v in result.items() if k != "candidates"}
        out["lease_id"] = lease_id
        return out


    # --- the scheduler policy artifact (scheduler-policy-routine design §6) --
    def _policy_runtime(policy_id: str):
        from .policy_runtime import POLICY_ID
        if policy_id != POLICY_ID:
            raise HTTPException(404, f"no policy {policy_id!r}; this broker serves {POLICY_ID}")
        runtime = getattr(broker, "policy_runtime", None)
        if runtime is None:
            raise HTTPException(503, "this broker runs no policy runtime (fleet broker only)")
        return runtime

    def _policy_admin(authorization):
        """Publishing changes routing for everyone: it needs an authenticated
        principal carrying `policy_admin`, and auth OFF refuses outright."""
        from .fleet_auth import POLICY_ADMIN, AuthError, bearer_token, principal_for
        principals = getattr(broker, "fleet_principals", None)
        if principals is None:
            raise HTTPException(403, "policy publishing requires fleet auth")
        try:
            who = principal_for(principals, bearer_token(authorization))
        except AuthError as e:
            raise HTTPException(e.status, e.detail)
        if not who.can(POLICY_ADMIN):
            raise HTTPException(403, f"'{who.name}' does not carry {POLICY_ADMIN}")
        return who

    @app.put("/fleet/policy/{policy_id}")
    def fleet_policy_put(policy_id: str, role: str = "active",
                         payload: Any = Body(...), authorization: str = Header(None)):
        """Publish an artifact (``role=active``) or up to two shadows
        (``role=shadow``, a JSON array). Validated by the native module, which
        recomputes the version; written atomically, previous kept."""
        from .policy_runtime import PolicyRouteError
        _policy_admin(authorization)
        runtime = _policy_runtime(policy_id)
        try:
            return runtime.publish(role, payload)
        except PolicyRouteError as e:
            raise HTTPException(e.status, e.detail)

    @app.get("/fleet/policy/{policy_id}")
    def fleet_policy_get(policy_id: str):
        return _policy_runtime(policy_id).status()

    @app.post("/fleet/policy/{policy_id}/revert")
    def fleet_policy_revert(policy_id: str, authorization: str = Header(None)):
        """Swap the previous artifact back in. A file swap: no model, no
        improver, nothing a bad policy can lock out."""
        from .policy_runtime import PolicyRouteError
        _policy_admin(authorization)
        runtime = _policy_runtime(policy_id)
        try:
            return runtime.revert()
        except PolicyRouteError as e:
            raise HTTPException(e.status, e.detail)

    # --- the provisioning control plane (v1) --------------------------------
    #
    # Three routes with a strict division of labour: /fleet/plan READS,
    # /fleet/operations SPENDS, GET /fleet/operations/{id} OBSERVES. See
    # `fleet_ops_api` for why they are separate from /fleet/admit, and
    # `openspec/specs/fleet-provisioning-operations/` for the requirements
    # they implement.
    def _ops_store():
        store = getattr(broker, "operation_store", None)
        if store is None:
            # Not configured is a 501, never an empty answer: a loop told "no
            # operations" by a broker that has no store would conclude the fleet
            # is idle and keep planning against a control plane that is not there.
            raise HTTPException(501, "this broker has no operation store "
                                     "(set LIVESTACK_LEDGER_DIR / run as a "
                                     "fleet broker)")
        return store

    def _ops_owner(authorization, payload):
        from .fleet_auth import AuthError, authenticate
        principals = getattr(broker, "fleet_principals", None)
        if principals is None:
            return payload.get("owner", "consumer"), None
        try:
            return authenticate(principals, authorization, payload.get("owner"))
        except AuthError as e:
            raise HTTPException(e.status, e.detail)

    @app.post("/fleet/plan")
    def fleet_plan(payload: dict = Body(default={}), authorization: str = Header(None)):
        """The whole plan for a caller-supplied queue. A READ: it reserves
        nothing, so calling it twice costs nothing and changes nothing.

        It reports what `/fleet/admit` never could: the actions for every job at
        once, the pools that were excluded and why, the reservations already
        outstanding, and the inputs the fleet did not actually know."""
        from .fleet_ops_api import build_plan
        owner, principal = _ops_owner(authorization, payload)
        regions = tuple(r.strip().lower()
                        for r in str(payload.get("regions") or "").split(",")
                        if r.strip())
        # The caller's own queue, plus the demand the broker itself could not
        # place. Without the second half a job answered with `Queue` never
        # reaches a plan, and a burst the scheduler would authorise never
        # happens — the seam this closes.
        jobs = list(payload.get("jobs") or [])
        if payload.get("include_demand", True) and getattr(broker, "fleet_demand", None):
            known = {str(j.get("job_id")) for j in jobs}
            jobs += [j for j in broker.fleet_demand.jobs()
                     if j["job_id"] not in known]
        return build_plan(
            broker.fleet_view(), jobs, owner=owner,
            policy=getattr(broker, "fleet_policy", None) or SchedulerPolicy(),
            pools=getattr(broker, "fleet_pools", ()),
            store=_ops_store(), usage=broker.owner_usage(),
            allow_regions=regions,
            vantage=payload.get("via") or payload.get("vantage") or "direct",
            runtime=getattr(broker, "policy_runtime", None))

    @app.post("/fleet/operations")
    def fleet_operation(payload: dict = Body(...), authorization: str = Header(None)):
        """Claim, then act. The claim is durable and synchronous; the provider
        call is not, so losing this reply costs nothing — the operation is
        already on disk and already counted against its owner's quota."""
        from .fleet_ops_api import (ActionRefused, deprovision, plan_is_current,
                                    provision)
        store = _ops_store()
        owner, principal = _ops_owner(authorization, payload)
        action = payload.get("action") or {}
        pools = getattr(broker, "fleet_pools", ())
        policy = getattr(broker, "fleet_policy", None) or SchedulerPolicy()
        runtime = getattr(broker, "policy_runtime", None)
        stale = plan_is_current(payload.get("plan_version") or "", policy=policy,
                                pools=pools, now=time.time(),
                                max_age_s=float(os.environ.get(
                                    "LIVESTACK_PLAN_MAX_AGE_S", "120")),
                                artifact_version=(runtime.artifact_version
                                                  if runtime is not None else None))
        if stale:
            raise HTTPException(409, stale)
        kind = str(action.get("type") or "")
        try:
            if kind == "provision":
                key = str(payload.get("idempotency_key") or "").strip()
                if not key:
                    # Refused rather than generated. A key the broker invented is
                    # a key the caller cannot repeat, which is the same as having
                    # none the moment a reply is lost.
                    raise HTTPException(400, "'idempotency_key' is required for a "
                                             "provision; the caller must choose it "
                                             "so it can repeat it")
                return provision(
                    action, store=store, pools=pools,
                    providers=getattr(broker, "fleet_providers", {}),
                    owner=owner, principal=principal.name if principal else None,
                    plan_version=payload.get("plan_version") or "",
                    idempotency_key=key, policy=policy,
                    usage=broker.owner_usage(),
                    announce_env=getattr(broker, "fleet_worker_env", {}),
                    allow_regions=tuple(
                        r.strip().lower()
                        for r in str(payload.get("regions") or "").split(",")
                        if r.strip()),
                    allow_unknown_region=bool(payload.get("allow_unknown_region")),
                    log=lambda m: print(m, flush=True))
            if kind == "deprovision":
                return deprovision(
                    action, store=store,
                    providers=getattr(broker, "fleet_providers", {}),
                    busy=lambda node: _drain_blocked(broker, node),
                    log=lambda m: print(m, flush=True))
        except ActionRefused as e:
            raise HTTPException(e.status, e.detail)
        raise HTTPException(400, f"action type {kind!r} is not one of "
                                 f"'provision' / 'deprovision'")

    @app.get("/fleet/ledger")
    def fleet_ledger(since: float = 0.0, limit: int = 200, kind: str = None):
        """Decision records, newest last — the retrospective, over HTTP.

        Read-only and deliberately narrow. It exists because the supervision
        loop's repair surface includes "read what this broker decided recently",
        and a repair turn that had to ssh into the broker to answer that would
        be a repair surface in name only. The records carry no secrets by
        construction (see `ledger.py`); `owner` is an id.
        """
        led = getattr(broker, "ledger", None)
        if led is None:
            raise HTTPException(501, "this broker writes no decision ledger "
                                     "(LIVESTACK_LEDGER=0)")
        return {"records": led.read(since=since or None, kind=kind,
                                    limit=max(1, min(int(limit), 1000))),
                "path": led.path}

    @app.get("/fleet/operations")
    def fleet_operations():
        """Every operation that is not terminal — what a supervision tick
        supervises, and what an operator reads when a burst went wrong."""
        return {"operations": [op.to_dict() for op in _ops_store().active()]}

    @app.get("/fleet/operations/{operation_id}")
    def fleet_operation_state(operation_id: str):
        """The correlated facts a gate reads: the state, the receipts, the
        structured error. Never the HTTP status of the dispatch that started it."""
        op = _ops_store().get(operation_id)
        if op is None:
            raise HTTPException(404, f"no operation {operation_id!r}")
        return op.to_dict()

    @app.get("/plan")
    def plan_preview():
        world = broker.snapshot([], state["last_evicted_at"])
        return {"plan": _plan(world, broker.policy).summary(),
                "resident": [(p.kind, p.device_id) for p in world.placements]}

    # Proactive reconcile loop: re-snapshot + re-plan with NO pending request every
    # `interval` seconds, so YakGrid reacts to the live situation BETWEEN admissions
    # — re-asserts the HARD_PIN floor, restores debounced SOFT_PINs once pressure
    # settles, and (since the snapshot now carries measured free) sheds idle units
    # when real VRAM drops below budget. Daemon thread: stops with the process.
    interval = float(os.environ.get("LIVESTACK_REPLAN_INTERVAL", "5"))
    if interval > 0:
        import threading

        def _run_probes(now):
            """Run each due hosted-health probe; exit 0 means the backend is a
            candidate again, anything else gates it out. One probe wedging must
            never take the reconcile loop with it — hence the per-probe try."""
            import subprocess
            for did, cfg in probes.items():
                st = probe_state.get(did)
                if st and now - st.get("at", 0.0) < float(cfg.get("interval_s", 60)):
                    continue
                try:
                    r = subprocess.run(cfg["cmd"], shell=True, timeout=20,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                    ok = r.returncode == 0
                    tail = (r.stdout or b"").decode(errors="replace")[-300:]
                except Exception as e:
                    ok, tail = False, str(e)
                probe_state[did] = {"cmd": cfg["cmd"], "ok": ok, "tail": tail,
                                    "at": now, "source": "probe"}
                broker.set_hosted_available(did, ok)

        def _reconcile_loop():
            while True:
                if hasattr(broker, "replan"):       # a part has come back or gone: plan now
                    if broker.replan.wait(interval):
                        time.sleep(0.2)             # several changes come together
                        broker.replan.clear()
                else:
                    time.sleep(interval)
                try:
                    if hasattr(broker, "reconcile_exclusive"):
                        broker.reconcile_exclusive()
                    # Reclaim BEFORE planning. A node that has evicted everything
                    # and still holds its allocator pool is memory no unit claims,
                    # so the planner has nothing to evict and would shed innocent
                    # units to relieve pressure it cannot actually fix. Give the
                    # pool back first, then plan against what is really free.
                    broker.sweep_leaks()
                    # Announce membership changes even when nothing probed this
                    # tick — a roster that rots in silence is the failure being
                    # fixed, so the sweep must not depend on probes happening.
                    broker.roster.tick()
                    # Forget registered peers gone past the prune window. Seeds
                    # survive, and an unset window prunes nothing at all.
                    broker.prune_absent()
                    # Probe BEFORE planning, so this cycle's snapshot plans
                    # against health that is seconds old, not minutes.
                    _run_probes(time.monotonic())
                    # Correlate: a node carrying an operation's id and
                    # reporting ready is the only thing that greens that
                    # operation. Cheap (it reads the view the tick already
                    # built) and it must happen on the broker's own clock —
                    # an operation whose supervision loop is down still has to
                    # stop being a pending create.
                    _settle_operations(broker)
                    p = broker.plan_and_apply([], state["last_evicted_at"])
                    _track(p)
                    if p.of(Evict) or p.of(Load):
                        print(f"[yakgrid] reconcile: {p.summary()}", flush=True)
                except Exception as e:  # a peer down etc. — keep looping
                    print(f"[yakgrid] reconcile error: {e}", flush=True)

        threading.Thread(target=_reconcile_loop, name="yakgrid-reconcile",
                         daemon=True).start()

        def _links_loop():
            """Time the links to the other hosts (one /peers GET each): the only distance signal
            not measured from here, and how a dead host is noticed. On its own thread, because
            a dead host costs a timeout and the plan loop must not pay it."""
            while True:
                try:
                    broker.measure_links()
                except Exception as e:
                    print(f"[yakgrid] links error: {e}", flush=True)
                time.sleep(interval)
        threading.Thread(target=_links_loop, name="yakgrid-links", daemon=True).start()

        def _on(event, act):
            def loop():
                while True:
                    event.wait()
                    event.clear()
                    try:
                        act()
                    except Exception as e:
                        print(f"[yakgrid] fault news error: {e}", flush=True)
                    time.sleep(0.3)         # changes in a burst are one message
            threading.Thread(target=loop, name="yakgrid-fault-news", daemon=True).start()

        def _read_hinted():
            hosts, broker.fault_hints = broker.fault_hints, set()
            broker.measure_links(only=hosts)
        if hasattr(broker, "fault_changed"):
            _on(broker.fault_changed, broker.tell_faults)
            _on(broker.fault_hinted, _read_hinted)
        if getattr(broker, "fault_watch", None) is not None:
            broker.fault_watch.start()

    return app


def watch_faults(broker, *, path=None, log=lambda m: print(m, flush=True)):
    """Give ``broker`` its fault record, kept across restarts, and the detectors that feed it."""
    from . import fault_detectors as fd
    from .device_leases import current_boot_id
    from .faults import FaultBook, default_path, notify_command
    host = broker.host_id
    path = path or default_path(host if broker.dispatch else f"fleet-{host}")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    book = FaultBook(path, log=log, notify=notify_command, host=host, boot_id=current_boot_id())
    broker.faults = book
    broker.outcomes = fd.Outcomes(
        book, elsewhere=lambda: [r for doc in list(broker.peer_faults.values()) for r in doc.get("outcomes") or []],
        other_copy=lambda part, job: _served_elsewhere(broker, part, job.split(":", 1)[-1]),
        started=lambda part: _node_started(broker, part))

    def elsewhere(scope):
        return len({p for doc in list(broker.peer_faults.values()) for p, row in (doc.get("faults") or {}).items()
                    if p.startswith(scope + ":") and p not in book.parts and isinstance(row, dict)
                    and row.get("auto") and row.get("out")})
    book.fenced_elsewhere = elsewhere
    book.fleet_size = lambda scope: {
        "host": len(broker.link_peers) + 1,
        "device": len(book.cards) + sum(doc["cards"] for doc in list(broker.peer_faults.values()) if isinstance(doc.get("cards"), int)),
        "service": len(broker.peer_units)}[scope]
    book.recheck = broker.work_done
    book.changed = broker.fault_moved
    book.host_is_back(host, current_boot_id())      # a planned reboot of this host ends here
    detectors = [fd.HostDetector(book, lambda: [e.split("=", 1)[0] for e in broker.link_peers if "=" in e],
                                 lambda: dict(broker.reach),
                                 lambda: {h: doc.get("reach") or {} for h, doc in list(broker.peer_faults.items())})]
    if broker.dispatch:     # one observer per machine: its host broker
        for peer in broker.peers:
            if hasattr(peer, "quiet"):
                peer.quiet = lambda d: bool(book.out(f"device:{d}"))
        gpu = fd.GpuDetector(book, _machine_name(), log=log)
        local = getattr(broker, "local_gpus", None)
        if local and local.state != "unreadable":
            # A card taken out while the machine was off is not watched any more: asked for by
            # uuid it never answers, and once every known card is out nobody looks for a new one.
            # What was recorded about it stays, so the same card put back is still out of service.
            gone = [d for d in book.cards if d.rpartition("/")[2] not in local.cards]
            for device in gone:
                log(f"[yakgrid] {device} is not in this machine any more; no longer watched")
                del book.cards[device]
            if gone:
                book.save()
            gpu.no_card = lambda: local.state == "none"
        detectors += [gpu, fd.DiskDetector(book, host, os.path.dirname(path)),
                      fd.MemoryDetector(book, host), broker.outcomes]
    broker.fault_watch = fd.FaultWatch(
        book, detectors, log=log,
        busy=lambda d: next((l["owner"] for l in [*broker.exclusive_store.active(d),
                                                  *broker.reservations.shares_on(d, broker._now())]), None))
    broker.fault_watch.before_look = lambda part: (
        broker.measure_links(only=None if not part else {part.split(":", 1)[1].split("/", 1)[0]})
        if not part.startswith("device:") else None)
    return broker.fault_watch


def _node_started(broker, part: str) -> float:
    """When the process that serves ``service:<device>/<model>`` started, or 0 when it does not say."""
    device, _, kind = part.split(":", 1)[-1].rpartition("/")
    times = [((getattr(p, "_snap", None) or {}).get("started_at") or 0.0) for p in broker.peers
             if (getattr(p, "_snap", None) or {}).get("device_id") == device
             and any(u.get("kind") == kind for u in (p._snap.get("units") or []))]
    return max((t for t in times if isinstance(t, (int, float))), default=0.0)


def _machine_name() -> str:
    """The host part of a card's id, as `facade.resolve_device_id` spells it."""
    import socket
    return (os.environ.get("LIVESTACK_MACHINE_ID") or "").strip() or socket.gethostname()


def _served_elsewhere(broker, part: str, kind: str) -> bool:
    """Is there another node for ``kind`` on a card that is in service, here or at another broker?"""
    here = part.split(":", 1)[1].rsplit("/", 1)[0]
    for (unit_kind, key) in list(broker.peer_units):
        device = broker._peer_device.get(key)
        if unit_kind == kind and device and device != here and not broker.device_out(device):
            return True
    return any(r.get("job") == f"load:{kind}" and r.get("ok") and str(r.get("part", "")).startswith("service:")
               and not broker.part_out(r["part"])
               for doc in list(broker.peer_faults.values()) for r in doc.get("outcomes") or [] if isinstance(r, dict))


def _queue_depths_from_status_peers(peers):
    """Sum valid waiting gauges from the peer snapshots already read by /status."""
    max_safe = (1 << 53) - 1
    totals = {}
    seen_kinds = set()
    incomplete_kinds = set()
    complete = True
    for peer in peers:
        if not isinstance(peer, dict) or "error" in peer:
            complete = False
            continue
        units = peer.get("units")
        if not isinstance(units, list):
            complete = False
            continue
        for unit in units:
            if not isinstance(unit, dict):
                complete = False
                continue
            kind = unit.get("kind")
            if not isinstance(kind, str) or not kind:
                complete = False
                continue
            seen_kinds.add(kind)
            queue = unit.get("queue")
            waiting = queue.get("waiting") if isinstance(queue, dict) else None
            if (isinstance(waiting, bool) or not isinstance(waiting, int) or
                    waiting < 0 or waiting > max_safe):
                incomplete_kinds.add(kind)
                continue
            total = totals.get(kind, 0) + waiting
            if total > max_safe:
                incomplete_kinds.add(kind)
            else:
                totals[kind] = total
    if not complete:
        return {kind: None for kind in seen_kinds}, False
    for kind in incomplete_kinds:
        totals[kind] = None
    # Keep known kinds in the projection even when their queue field is absent
    # or malformed, so status can distinguish "unknown" from "not present".
    return {kind: totals.get(kind) for kind in seen_kinds}, True


def _share_claim(body: dict) -> dict:
    """``{device_id, owner, vram_bytes}`` of a shared claim, or HTTP 400."""
    from fastapi import HTTPException
    claim = {k: body.get(k) for k in ("device_id", "owner", "vram_bytes")} if isinstance(body, dict) else {}
    if (any(not isinstance(claim.get(k), str) or not claim[k] for k in ("device_id", "owner"))
            or type(claim.get("vram_bytes")) is not int or claim["vram_bytes"] <= 0):
        raise HTTPException(400, "a shared claim needs device_id, owner and a positive integer vram_bytes")
    return claim


def _share_ttl(body: dict) -> float:
    from fastapi import HTTPException
    ttl = body.get("ttl_seconds", 120.0)
    if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or not 1 <= ttl <= 600:
        raise HTTPException(400, "ttl_seconds must be from 1 to 600")
    return float(ttl)


def _release_report(body: dict) -> dict:
    """``hosted_release`` keywords from a release body, or HTTP 422."""
    import math
    from fastapi import HTTPException
    problems = []
    out = {}
    if "status" in body:
        if body["status"] not in ("ok", "failed"):
            problems.append(f"status must be \"ok\" or \"failed\", got {body['status']!r}")
        else:
            out["caller_ok"] = body["status"] == "ok"
    if "wall_s" in body:
        w = body["wall_s"]
        if (isinstance(w, bool) or not isinstance(w, (int, float))
                or not math.isfinite(w) or w < 0 or w > 365 * 24 * 60 * 60):
            problems.append(f"wall_s must be a finite number from 0 through 365 days, got {w!r}")
        else:
            out["job_wall_s"] = float(w)
    if problems:
        raise HTTPException(422, "; ".join(problems))
    return out


def _settle_operations(broker) -> None:
    """Green the operations whose node has announced, and fail the ones whose
    deadline passed. Both on the broker's own tick, so an operation's fate does
    not depend on the supervision loop being alive.

    Silence is not success and it is not failure either: an operation that is
    neither correlated nor expired simply stays where it is, still counted, and
    `GET /fleet/operations` still shows it.
    """
    store = getattr(broker, "operation_store", None)
    if store is None:
        return
    from .fleet_workers import announce_from_view
    for op in announce_from_view(store, broker.fleet_view()):
        print(f"[fleet] {op.operation_id} announced as {op.node_id}", flush=True)
    for op in store.expire():
        print(f"[fleet] {op.operation_id} FAILED: {op.reason} "
              f"(instance {op.provider_instance_id or 'unknown'} may still be "
              f"billing)", flush=True)


def _drain_blocked(broker, node_id: str) -> Optional[str]:
    """Why this node may not be released, or None.

    Three independent reasons, each named rather than folded into a boolean:
    a live lease, a membership row that still says the node is serving, and the
    node simply not being one this broker can see. The last one matters — a node
    that has fallen out of the view is not evidence that it is empty, it is
    evidence that we cannot tell, and "cannot tell" must not read as "safe".
    """
    held = broker.leases_on(node_id)
    if held:
        return f"{held} active lease(s) on {node_id}"
    view = broker.fleet_view()
    row = next((n for h in (view.get("hosts") or {}).values()
                for n in (h.get("nodes") or [])
                if facade_id(n.get("peer", "")) == node_id), None)
    if row is None:
        return (f"{node_id} is not in the fleet view; its state is unknown, "
                f"which is not the same as empty")
    in_flight = (row.get("load") or {}).get("in_flight")
    if isinstance(in_flight, (int, float)) and in_flight > 0:
        return f"{node_id} reports in_flight={in_flight}"
    return None


def _node_control_token_from_env(env=None) -> Optional[str]:
    """Read hostd's outbound node-control credential without putting it in argv.

    A configured file must be private and contain one non-empty token. Failure is
    fatal: silently dropping the credential turns broker dispatch into repeated
    401s while admission still appears to work.
    """
    from pathlib import Path
    source = os.environ if env is None else env
    filename = (source.get("LIVESTACK_NODE_CONTROL_TOKEN_FILE") or "").strip()
    if not filename:
        return None
    path = Path(filename)
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        raise RuntimeError(f"node control token file must be mode 0600: {path}")
    token = path.read_text().strip()
    if not token or "\n" in token:
        raise RuntimeError(f"node control token file must contain one token: {path}")
    return token


def main():
    meshlink_runtime.startup_check(lambda m: print(m, flush=True))
    # Nodes report for duty (POST /peers), so these localhost guesses are no
    # longer how membership is *meant* to work — but they stay, as seeds.
    #
    # Deleting them was the first instinct and it was wrong. The objection to a
    # guess was that a wrong seed and a dead node produced identical output
    # (this fleet's polyasr serves 8765, not the 8766 named here) — and that is
    # precisely what membership now fixes: a wrong seed shows up in GET /peers
    # as `mia` with its connect error, probed on a backoff instead of every
    # cycle. The guess became cheap and visible at the same moment it became
    # unnecessary.
    #
    # What removing them would have cost is real: every deployment that relies
    # on this default loses its whole roster on upgrade, silently, until its
    # nodes are also upgraded to announce themselves. node-d is exactly that
    # deployment — no LIVESTACK_PEERS in its unit file, three peers found only
    # by this default.
    #
    # The explicit opt-out is "none"/"off"/"-": a peerless broker (the build
    # broker — only hosted devices, no model nodes at all) should not spend its
    # reconcile loop probing three localhost guesses that can never answer.
    peers_env = os.environ.get("LIVESTACK_PEERS", "").strip()
    if peers_env.lower() in ("none", "off", "-"):
        peer_urls = []
    elif peers_env:
        peer_urls = [u.strip() for u in peers_env.split(",") if u.strip()]
    else:
        peer_urls = ["http://127.0.0.1:8766/livestack",   # polyasr
                     "http://127.0.0.1:8100/livestack",   # polytts
                     "http://127.0.0.1:8844/livestack"]   # chipgen
    guessed_peers = [] if peers_env else list(peer_urls)
    import json
    device_config = {}
    dev_env = os.environ.get("LIVESTACK_DEVICES", "").strip()
    if dev_env:
        # Local:  {"host-b/gpu0": {"vram_gb": 48, "reserved_gb": 3}, ...}
        # Hosted: {"qwen-sg": {"hosted": true, "concurrency": 8,
        #                      "cost_bias": -1, "labels": {"region": "apac-sg"}}}
        #
        # A NEGATIVE cost_bias makes the hosted backend the default — it beats
        # even a warm local replica, which is how interactive ASR moves off the
        # card and leaves it for align/diarize/chipgen. A positive bias makes it
        # overflow-only. Hosted rows carry no vram and are never discovered.
        for did, c in json.loads(dev_env).items():
            if c.get("hold"):
                # {"gpu0": {"hold": "histo training"}} — reserved for a human:
                # the planner never places, evicts from or warms onto it.
                device_config[did] = {"hold": str(c["hold"])}
                continue
            if c.get("hosted"):
                device_config[did] = {k: c[k] for k in
                                      ("hosted", "concurrency", "cost_bias", "labels", "host_id")
                                      if k in c}
                continue
            device_config[did] = {"vram_bytes": int(float(c["vram_gb"]) * GB),
                                  "reserved": int(float(c.get("reserved_gb", DEFAULT_RESERVED_GB)) * GB)}
    # Kinds no peer reports — e.g. "build" on a peerless BUILD-host broker:
    # {"build": {"priority": 20}}. Without this, admit() defers "unknown kind".
    extra_units = {}
    units_env = os.environ.get("LIVESTACK_UNITS", "").strip()
    if units_env:
        for kind, u in json.loads(units_env).items():
            extra_units[kind] = Unit(kind, {}, priority=u.get("priority", 100),
                                     residency=Residency.UNPINNED)
    # Membership thresholds. The defaults are the whole point — a fleet should
    # not have to configure these to get sane behaviour (see policy_from_env for
    # the prune window, the one delete-shaped bound among them).
    membership = policy_from_env(os.environ)
    print(f"[hostd] peer prune window: "
          f"{'disabled' if membership.prune_after_s is None else f'{membership.prune_after_s:.0f}s'}",
          flush=True)
    # apply (default) = host broker; observe = fleet broker. The default is what
    # keeps every existing deployment byte-for-byte unchanged.
    dispatch = os.environ.get("LIVESTACK_DISPATCH", "apply").strip().lower() != "observe"
    port = int(os.environ.get("LIVESTACK_BROKER_PORT", "8799"))
    host_id = os.environ.get("LIVESTACK_HOST_ID", "").strip() or _hostname()
    emitter_id = f"{host_id}:{port}"
    from .ledger import ledger_from_env
    ledger = ledger_from_env(
        "decisions-" + host_id if dispatch else "fleet-decisions",
        # The fleet broker sees every host, so it writes more: 64 MiB x 4 to the
        # host broker's 32 x 4. Both are bounded by the same writer; see rule 10
        # and `_plans/decision-ledger.md` §6.
        32 if dispatch else 64,
        log=lambda m: print(m, flush=True),
    )
    from .snapshots import snapshot_store_from_env
    snapshot_store = (snapshot_store_from_env("decisions-" + host_id if dispatch else "fleet-decisions",
                                              log=lambda m: print(m, flush=True))
                      if ledger is not None else None)
    link_env = os.environ.get("LIVESTACK_LINK_PEERS", "").strip()
    link_peers = [u.strip().rstrip("/") for u in link_env.split(",") if u.strip()]
    # A MALFORMED QUOTA MUST NOT TAKE THE BROKER DOWN.
    #
    # Found the hard way on 2026-09-05: systemd strips the double quotes out of
    # `Environment={"a": 1}`, so the value arrived as `{a: 1}`, `json.loads`
    # raised at import, and the fleet broker crash-looped. The typo was mine;
    # the crash was the code's. Per-account quotas are the setting that changes
    # most often — a tenant arrives, a tenant leaves — so it is the one most
    # likely to be mistyped, and a fleet-wide outage is a wildly disproportionate
    # answer to a missing quote.
    #
    # It degrades LOUDLY rather than silently, and `/fleet` reports what is
    # actually in force, because a config error that quietly disables a safety
    # control is the failure this is trying to avoid in the first place.
    def _quota_int(name):
        raw = os.environ.get(name, "").strip()
        if not raw:
            return None
        try:
            return int(raw)
        except ValueError:
            print(f"[yakgrid] {name}={raw!r} is not a number — NO CEILING is in "
                  f"force; GET /fleet reports the effective quota", flush=True)
            return None

    def _quota_map(name):
        raw = os.environ.get(name, "").strip()
        if not raw:
            return {}
        try:
            got = json.loads(raw)
            if not isinstance(got, dict):
                raise ValueError("not an object")
            return {str(k): int(v) for k, v in got.items()}
        except Exception as e:
            print(f"[yakgrid] {name}={raw!r} is not a JSON object of "
                  f"account->int ({e}) — per-account OVERRIDES are ignored; the "
                  f"fleet-wide ceiling still applies. NOTE systemd strips double "
                  f"quotes: write Environment='{name}={{\"acct\": 3}}'",
                  flush=True)
            return {}

    from .fleet_auth import RELAY_ANY, principals_from_env
    fleet_principals = principals_from_env(log=lambda m: print(m, flush=True))
    fleet_policy = SchedulerPolicy(
        max_concurrent_per_account=_quota_int("LIVESTACK_ACCOUNT_QUOTA"),
        account_quotas=_quota_map("LIVESTACK_ACCOUNT_QUOTAS"),
        fair_share_penalty_s=float(
            os.environ.get("LIVESTACK_FAIR_SHARE_PENALTY_S", "30") or 30),
    )
    if fleet_principals is None:
        # Auth off is a STATE, not an absence — said out loud at startup and
        # reported by GET /fleet, because the day tokens flip on nobody should
        # have to diff journals to notice.
        print("[yakgrid] fleet auth is OFF — no principal source configured "
              "(LIVESTACK_FLEET_TOKENS_FILE or LIVESTACK_FLEET_TOKENS); "
              "`owner` comes from the request body", flush=True)
        if fleet_policy.max_concurrent_per_account is not None:
            # The one combination that is quietly useless: a ceiling counted
            # against an owner any caller can choose. Said loudly rather than
            # left to be discovered by whoever eventually reads the ledger.
            print("[yakgrid] WARNING account quota is set but fleet auth is "
                  "OFF — `owner` comes from the request body, so the quota is "
                  "advisory and any caller can spend any account's capacity",
                  flush=True)
    elif fleet_principals:
        print(f"[yakgrid] /admit and /fleet/admit require a bearer token; "
              f"{len(fleet_principals)} principal(s): "
              + ", ".join(sorted(
                  f"{p.name}"
                  + (f"->{p.owner}" if p.owner
                     else "->ANY OWNER" if p.delegate_prefix == RELAY_ANY
                     else f"->{p.delegate_prefix}*")
                  for p in fleet_principals.values())), flush=True)
    else:
        # A source was configured but yielded nothing (refused file, malformed
        # JSON, every entry rejected). Failing closed, per load_principals'
        # own promise — this is an alarm state, not "auth off".
        print("[yakgrid] fleet auth is ON but the principal table is EMPTY "
              "— every caller gets 401 until the token source is fixed. A "
              "broker that cannot identify anyone must refuse everyone, not "
              "admit anyone", flush=True)
    print(f"[yakgrid] account quota: "
          f"{fleet_policy.max_concurrent_per_account or 'NO CEILING'}"
          f"{f' (overrides: {dict(fleet_policy.account_quotas)})' if fleet_policy.account_quotas else ''}"
          f", fair-share penalty {fleet_policy.fair_share_penalty_s:.0f}s",
          flush=True)
    node_control_token = _node_control_token_from_env()
    device_meters = json.loads(os.environ.get("LIVESTACK_DEVICE_METERS", "{}"))
    local_gpus = None
    if dispatch:            # a fleet broker plans other machines' cards, not its own
        from .gpu_identity import LocalGpus, machine_names
        local_gpus = LocalGpus(machine_names(host_id), log=lambda m: print(m, flush=True))
        print(f"[yakgrid] NVIDIA cards here: {local_gpus.view()}", flush=True)
        device_meters = local_gpus.meters(device_meters)
        local_gpus.watch()
    broker = build_broker(
        peer_urls, device_config=device_config,
        default_vram_gb=float(os.environ.get("LIVESTACK_VRAM_GB", "24")),
        default_reserved_gb=float(os.environ.get("LIVESTACK_RESERVED_GB", str(DEFAULT_RESERVED_GB))),
        membership=membership,
        extra_units=extra_units,
        dispatch=dispatch, ledger=ledger, emitter_id=emitter_id,
        node_control_token=node_control_token,
        device_meters=device_meters,
    )
    broker.local_gpus = local_gpus
    broker.node_control_token = node_control_token
    for url in guessed_peers:
        # Defaults, not configuration: one that never answers is forgotten once mia.
        broker.roster.seed(url.rstrip("/"), guessed=True)
    broker.host_id = host_id
    # Every broker keeps a catalog: a host broker observes its nodes into it; the fleet
    # broker holds units declared to it (`POST /yakgrid/units`).
    from .unit_catalog import UnitCatalog, default_path
    broker.catalog = UnitCatalog(default_path(host_id if dispatch else f"fleet-{host_id}"))
    if dispatch:
        # Measured load times survive a restart (`reservations.py`); the rest of the
        # reservation ledger is rebuilt from what nodes report and cards read.
        from .reservations import ReservationLedger
        broker.reservations = ReservationLedger(
            log=lambda m: print(m, flush=True),
            load_times_path=os.path.join(
                os.environ.get("LIVESTACK_LEDGER_DIR") or os.path.expanduser("~/.cache/livestack"),
                f"load-times-{host_id}.json"))
    # The shared host-RAM ledger (host_ledger.py), on the broker that DISPATCHES
    # on this Linux machine — the one master of its RAM, as of its cards. A
    # fleet broker observes other machines and has no local ledger to keep.
    if dispatch and sys.platform.startswith("linux"):
        from .host_ledger import HostLedger
        broker.host_ledger = HostLedger()
        print(f"[yakgrid] host-RAM ledger: {broker.host_ledger.path}", flush=True)
    broker.link_peers = link_peers
    watch_faults(broker)
    broker.snapshot_store = snapshot_store
    broker.fleet_policy = fleet_policy
    broker.fleet_principals = fleet_principals
    if not dispatch:
        # The target choice as a compiled policy (scheduler-policy-routine).
        # Fleet broker only: it is the one process whose /fleet/admit places
        # jobs fleet-wide, and the one whose choices are recorded.
        from .policy_runtime import PolicyRuntime
        broker.policy_runtime = PolicyRuntime.from_env(
            log=lambda m: print(m, flush=True))
        _ps = broker.policy_runtime.status()
        print(f"[policy] {_ps['policy_id']}: source={_ps['source']} "
              f"version={_ps['active']['version']} mode={_ps['mode']} "
              f"native={_ps['native']} records="
              f"{_ps['records']['unavailable'] or _ps['records']['stream']}"
              + (f" DEGRADED: {', '.join(_ps['degraded'])}" if _ps["degraded"] else ""),
              flush=True)

    # --- the provisioning control plane -------------------------------------
    #
    # Pools are an OPERATOR statement (which machines, where, at what price, how
    # many) — livestack cannot discover willingness or price. With none declared
    # the broker plans and admits exactly as before and can never provision,
    # which is the correct behaviour for every host broker and for a fleet
    # broker nobody has given a budget to.
    import json as _json
    from .fleet_demand import DemandRegister
    from .fleet_operations import store_from_env
    from .fleet_ops_api import providers_from_env
    from .fleet_pools import parse_pools
    _say = lambda m: print(m, flush=True)  # noqa: E731
    broker.fleet_pools = parse_pools(
        os.environ.get("LIVESTACK_FLEET_POOLS", ""), log=_say)
    broker.fleet_providers = providers_from_env(broker.fleet_pools, log=_say)
    # What a provisioned worker needs in its environment to find its way home.
    # `LIVESTACK_OPERATION_ID` is added per operation by the runner; everything
    # else is operator config, because only the operator knows which address of
    # this broker a machine in another datacentre can actually reach.
    try:
        broker.fleet_worker_env = {
            str(k): str(v) for k, v in
            _json.loads(os.environ.get("LIVESTACK_FLEET_WORKER_ENV", "") or "{}").items()}
    except Exception as e:
        broker.fleet_worker_env = {}
        _say(f"[fleet] LIVESTACK_FLEET_WORKER_ENV is malformed ({e}); provisioned "
             f"workers will boot with NO broker address and will never announce")
    broker.fleet_demand = DemandRegister(
        ttl_s=float(os.environ.get("LIVESTACK_DEMAND_TTL_S", "120")),
        max_entries=int(os.environ.get("LIVESTACK_DEMAND_MAX", "256")),
        log=_say)
    _say(f"[fleet] demand register: {broker.fleet_demand.max_entries} shape(s), "
         f"{broker.fleet_demand.ttl_s:.0f}s TTL (a decaying signal, not a queue: "
         f"a caller that stops asking stops counting)")
    broker.operation_store = store_from_env(
        ledger=ledger, emitter_id=emitter_id, log=_say)
    _say(f"[fleet] operation store -> {broker.operation_store.path} "
         f"(bound: {broker.operation_store.max_records} records"
         + (f", {broker.operation_store.max_age_s / 86400:.0f}d"
            if broker.operation_store.max_age_s else ", age window disabled") + ")")
    # A pool the adapter cannot actually build from is reported AT STARTUP, not
    # at the first burst. The alternative is a claimed operation that holds its
    # owner's quota and then fails on a parameter that was missing all along.
    from .fleet_pools import spec_for as _spec_for
    for _pool in broker.fleet_pools:
        _adapter = broker.fleet_providers.get(_pool.provider)
        if _adapter is None:
            continue
        _problems = _adapter.validate_spec(
            _spec_for(_pool, announce_env=broker.fleet_worker_env))
        if _problems:
            _say(f"[fleet] pool {_pool.id!r} CANNOT PROVISION: "
                 + "; ".join(_problems)
                 + ". It will be planned and every create will be refused as "
                   "request_or_workload_fault. Fix the declaration.")
        elif _pool.tier.name == "SPOT":
            _say(f"[fleet] pool {_pool.id!r} buys SPOT (SpotStrategy=SpotAsPriceGo)"
                 + (f", price limit ¥{_pool.spot_price_limit}/h"
                    if _pool.spot_price_limit is not None else ", provider cap"))

    # RECONCILE BEFORE SERVING. An operation caught mid-create by the last
    # shutdown is resolved by asking the provider, never by creating again —
    # and until it is resolved it keeps holding its owner's quota. Doing this
    # after the port is open would let a claim race a create whose outcome is
    # still unknown.
    from .fleet_workers import recover_all
    recover_all(broker.operation_store, broker.fleet_providers, log=_say)

    import uvicorn
    role = "host broker" if dispatch else "fleet broker (observe-only)"
    print(f"[yakgrid] {role} on :{port} as {host_id} over {len(broker.peers)} "
          f"seeded peers and {len(link_peers)} link peers "
          f"(nodes self-register at POST /peers; GET /peers shows membership; "
          f"GET /fleet shows the fleet)", flush=True)
    if ledger is not None:
        print(f"[yakgrid] decision ledger -> {ledger.path} "
              f"({ledger.max_bytes // (1024 * 1024)} MiB x {ledger.max_files}"
              + (f", {ledger.max_age_s / 86400:.0f}d" if ledger.max_age_s
                 else ", age window disabled") + ")", flush=True)
    # Native stream producers (services-own-their-streams). A no-op unless YAKGRID_STREAMS=1.
    from .hostd_streams import start_for_hostd, stop_streams_runtime
    from .identity_facts import IdentitySnapshotPublisher, valid_identity
    authority_id = os.environ.get("LIVESTACK_IDENTITY_AUTHORITY_ID", "").strip()
    identity_publisher = (IdentitySnapshotPublisher("livestack", authority_id)
                          if valid_identity(authority_id, max_bytes=220) else None)
    runtime = start_for_hostd(broker, host_id, not dispatch,
                              lambda m: print(m, flush=True),
                              identity_publisher=identity_publisher)
    try:
        uvicorn.run(build_app(broker), host="0.0.0.0", port=port)
    finally:
        stop_streams_runtime(runtime)


def _hostname() -> str:
    import socket
    try:
        return socket.gethostname().split(".")[0]
    except Exception:
        return "host"


if __name__ == "__main__":
    main()
