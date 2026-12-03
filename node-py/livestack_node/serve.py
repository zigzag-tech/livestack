"""attach() — the one call both polyasr and polytts make, identically, to become
livestack nodes. The server builds its ManagedUnits (with per-unit
ResidencyPolicy for pinning) and supplies a ``gpu_call`` that runs a thunk under
its GPU discipline; everything else is uniform.

    manager, coord = attach(app, host_id="node-d", kind="polyasr",
                            units=units, idle_seconds=180, coload=True,
                            gpu_call=gpu_call)

Only ``coload`` (True for polyasr's co-resident units, False for polytts'
one-model-in-VRAM engines) and which unit is HARD_PIN differ between the two.
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

from .coordinator import LivestackCoordinator
from .facade import _machine_name, build_router, resolve_device_id
from .lease import Capability


def _footprint_signature(units: Dict[str, object]) -> str:
    """A short fingerprint of the unit set + declared footprints. The persisted
    activation store is keyed by this, so a model/footprint change invalidates stale
    values instead of trusting a possibly-too-low reserve (the OOM direction).

    A footprint is an int (VRAM bytes, as it always was) or a resource VECTOR
    ({vram_bytes, ram_bytes, ...} — a unit that also pins host RAM). The whole
    vector is fingerprinted: a change in EITHER dimension is a different model
    and must discard the learned values."""
    items = []
    for n, u in units.items():
        fp = getattr(u, "footprint", 0) or 0
        vec = tuple(sorted(fp.items())) if isinstance(fp, dict) else int(fp)
        items.append((str(n), vec))
    items.sort()
    return hashlib.sha256(repr(items).encode()).hexdigest()[:16]


class WorkCounter:
    """The server's own count of the work it is doing, for ``attach(in_flight=)``.

    Both a counter and a context manager, on purpose: one object is passed to
    ``attach`` and wrapped around the handler, so the number reported and the
    number maintained cannot drift apart::

        busy = counting()
        attach(app, ..., in_flight=busy)

        @app.post("/transcribe")
        async def transcribe(...):
            async with busy:
                return await do_work()

    Thread-safe, and correct under an exception (the decrement is in a
    ``finally``): a handler that raises must not leave the engine looking
    permanently busy, which is the failure mode that would strand a healthy node.
    """

    __slots__ = ("_n", "_lock")

    def __init__(self) -> None:
        self._n = 0
        self._lock = threading.Lock()

    def __call__(self) -> int:
        return self._n

    def __int__(self) -> int:
        return self._n

    def acquire(self) -> "WorkCounter":
        """Count one unit of work. Pair with :meth:`release`.

        The explicit pair exists for work whose lifetime does not fit a ``with``
        block — a streaming response, say, which is in flight until its last byte
        reaches the caller and so outlives the handler that created it.
        """
        with self._lock:
            self._n += 1
        return self

    def release(self) -> None:
        with self._lock:
            self._n = max(0, self._n - 1)

    def __enter__(self) -> "WorkCounter":
        return self.acquire()

    def __exit__(self, *_exc) -> None:
        self.release()

    async def __aenter__(self) -> "WorkCounter":
        return self.__enter__()

    async def __aexit__(self, *_exc) -> None:
        self.__exit__()


def announce_targets(mesh_target, prefix: str, port: int,
                     node_host: Optional[str]) -> List[Tuple[str, Optional[str]]]:
    """Every (announced URL, self-probe URL) this node registers.

    A mesh identity is ADDITIVE to the http one (meshlink-rollout.md: "HTTP
    peers are never deprecated; mixed rosters are the tested steady state").
    Announcing only the mesh name made the node vanish from every broker that
    cannot dial `mesh://` — measured 2026-09-27 on node-a: hostd and
    fleetd ran releases older than MeshPeer, `tower-llm` sat MIA for 17 h with
    "unknown url type: mesh", and every 27B consumer lost its only unit. The
    broker de-duplicates the pair by node_id, which the facade reports as the
    mesh identity for both (DR-2), so announcing twice never counts one GPU
    twice.

    The http URL is dropped only when `LIVESTACK_NODE_HOST` IS the daemon_id:
    that operator said this node has no reachable address.
    """
    from . import mesh_attach
    host = (node_host or "127.0.0.1").strip()
    targets: List[Tuple[str, Optional[str]]] = []
    if mesh_target is not None:
        # The self-probe stays on loopback: the mesh URL names a door at the
        # far end of this node's OWN tunnel, and dialing it from here is a
        # self-dial through the relay (announce.facade_answers).
        targets.append((mesh_target.advertised_url_for(prefix),
                        f"http://127.0.0.1:{port}{prefix}"))
        if mesh_attach.looks_like_daemon_id(host):
            return targets
    targets.append((f"http://{host}:{port}{prefix}", None))
    return targets


def counting() -> WorkCounter:
    """A fresh :class:`WorkCounter`. See ``attach(in_flight=)``."""
    return WorkCounter()


def _own_cgroup(proc_self: str = "/proc/self/cgroup") -> "str | None":
    """This process's cgroup v2 path, relative to the cgroup root
    (`system.slice/harmony-llm.service`) — the same spelling a workload
    worker's `host_services` entry uses. None off cgroup v2."""
    try:
        with open(proc_self, "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("0::"):
                    path = line.strip()[3:].lstrip("/")
                    return path or None
    except OSError:
        return None
    return None


def _publish_planned_service(units, interval_s: float = 30.0, ttl_s: float = 120.0) -> None:
    """Tell the host's RAM ledger that THIS cgroup's host RAM is planned by the
    host broker, when any unit here declares `ram_bytes` (host_ledger.py).

    Workload placement then stops charging this server its learned peak while
    it is cold — the broker charges a load when one is waiting or running, and
    only then. Refreshed on a timer and left to lapse when the process dies: a
    stopped server must not keep the claim that its RAM is somebody's plan."""
    import sys
    import threading
    if not sys.platform.startswith("linux"):
        return
    planned = sorted(name for name, u in units.items()
                     if isinstance(getattr(u, "footprint", None), dict)
                     and float(u.footprint.get("ram_bytes", 0) or 0) > 0)
    cgroup = _own_cgroup() if planned else None
    if not planned or not cgroup:
        return
    from .host_ledger import HostLedger
    ledger = HostLedger()

    def refresh():
        while True:
            ledger.put("service", cgroup, ttl_s=ttl_s, units=planned, pid=os.getpid())
            time.sleep(interval_s)

    threading.Thread(target=refresh, name="host-ledger-service", daemon=True).start()
    print(f"[livestack] host-RAM ledger: {cgroup} planned by the host broker "
          f"for {', '.join(planned)}", flush=True)


def attach(app, *, host_id: str, kind: str, units: Dict[str, object],
           idle_seconds: int, coload: bool, gpu_call: Callable[[Callable], object],
           prefix: str = "/livestack", device_meter="auto", port=None,
           readiness: Callable[[], dict] = None,
           device_id: Optional[str] = None,
           in_flight: Optional[Callable[[], int]] = None,
           inventory=None,
           preload=None,
           backend: Optional[str] = None,
           launch=None):
    """``device_meter``: a zero-arg callable -> measured {capacity,free} (see
    meters.py), ``"auto"`` to pick one by backend (CUDA/MLX), or ``None`` to report
    no live memory. Defaulting to "auto" means a node becomes memory-aware on
    redeploy with no server-side change.

    ``device_id`` names the device this node occupies. Omit it and it is derived
    from the backend (CUDA device UUID / MLX / the legacy ``{host_id}/gpu0``) —
    see :func:`livestack_node.facade.resolve_device_id`. A node that passes
    nothing on a single-GPU host keeps exactly today's id.

    ``in_flight`` is the server's own count of the work it is currently doing.
    Supply it whenever a request does not take a lease — a streaming ASR socket,
    an LLM proxy — because the lease-derived fallback reports 0 for those while
    the engine is saturated. The report always says which of the two it is
    (``load.in_flight_source``: ``"server"`` or ``"leases"``), so a consumer can
    tell "0 because idle" from "0 because this node cannot see its own work".
    :func:`livestack_node.counting` is the usual way to maintain it.

    ``inventory`` is what this node HAS, as opposed to what it IS: a mapping
    like ``{"voice": [...]}``, or a zero-arg callable returning one. It is
    published on ``/capability`` and reaches the fleet broker, so a caller can
    ask for "a polytts in North America that has THIS voice" in one request
    (``/fleet/rank?require=voice:<id>``) instead of resolving a host and then
    discovering the voice lives on the other one. Pass a callable when the
    answer changes at runtime — cloning a voice adds one.

    ``preload`` warms a unit (a name, a list of names, or a zero-arg callable)
    AFTER the server is answering, not before. Use it instead of loading a
    model in a startup hook — see :func:`_start_preload` for the deadlock that
    costs.

    ``backend`` is WHERE this node computes — ``"cpu"``, ``"cuda"``, ``"mlx"``
    — stated once, by the code that knows it. It is stamped onto every unit's
    ``attributes`` as ``backend``, OVERWRITING any declared value: it is a fact
    about this process, and a unit file claiming otherwise is the lying
    attribute (a request for ``backend=cpu`` routed to a card). ``"cpu"`` also
    moves the node off every card — device ``{machine}/cpu``, a host-RAM meter,
    no CUDA activation sampling — so loading its units takes no GPU room and
    the planner never evicts a GPU unit to make space for one. ``None`` keeps
    today's behaviour exactly.

    Each ``manager.run()`` GPU op is bracketed by an :class:`ActivationObserver` that
    measures that unit's exact peak activation and reports it as headroom for the planner
    to reserve. Learned high-waters persist across restarts (keyed by a footprint
    signature, so a model change discards stale values). Disable with
    ``LIVESTACK_ACT_SAMPLE_S=0``; absent CUDA (MLX/CPU) the node just doesn't
    live-measure."""
    from .manager import ModelManager
    from .measure import ActivationTracker, ActivationObserver, alloc_meter

    # Resolve identity BEFORE the meter, because the meter is checked against it:
    # a meter reading a card this process is not on reports a confident wrong
    # number, which is worse than reporting none (see meters.auto_meter).
    if backend is not None:
        backend = str(backend).strip().lower()
        if not backend:
            raise ValueError("attach(backend=) must name a backend, e.g. 'cpu'")
        for unit in units.values():
            attrs = getattr(unit, "attributes", None)
            if isinstance(attrs, dict):
                attrs["backend"] = backend
    device_id = resolve_device_id(host_id, device_id, backend=backend)

    if device_meter == "auto" and backend == "cpu":
        from .meters import host_ram_meter
        device_meter = host_ram_meter()
    if device_meter == "auto":
        from .meters import auto_meter
        # The meter is checked AGAINST the resolved identity: a meter reading a
        # card this process is not on produces a confident wrong number, which
        # is worse than producing none.
        device_meter = auto_meter(device_id)

    tracker = None
    observer = None
    # A CPU node has no device allocator to sample; an importable torch would
    # otherwise measure a CARD this node never uses.
    if backend != "cpu" and os.environ.get("LIVESTACK_ACT_SAMPLE_S", "1") != "0":
        meter = alloc_meter()
        if meter is not None:
            store = os.environ.get("LIVESTACK_ACT_STORE")
            if store is None:
                d = os.path.expanduser("~/.cache/livestack")
                try:
                    os.makedirs(d, exist_ok=True)
                    store = os.path.join(d, f"activation-{host_id}-{kind}.json")
                except Exception:
                    store = None
            tracker = ActivationTracker(store_path=store or None,
                                        signature=_footprint_signature(units),
                                        known_units=units.keys())
            observer = ActivationObserver(tracker, meter=meter)

    coordinator = LivestackCoordinator(host_id, coload=coload, usage_ttl_seconds=idle_seconds)
    manager = ModelManager(units, idle_seconds, coordinator=coordinator,
                           activation_observer=observer)

    # WHICH PROCESS this is, as opposed to which card it is on or what it calls
    # itself. A broker routinely holds the same node twice — once as a localhost
    # seed and once as the address the node announced — and counted it as two,
    # so one polytts became two resident voxcpm and the planner modelled 35 GB of
    # units on a 24 GB card. Hostname plus listening port is the one pair that
    # says "same process" across two URLs; without a port there is no identity to
    # state, and the broker keeps its old (duplicating) behaviour rather than
    # guessing one.
    early_port = port if port is not None else os.environ.get("LIVESTACK_NODE_PORT")

    # Mesh identity (DR-2) resolves from the environment BEFORE node_id: for a
    # mesh-attached node the stable identity is realm+daemon_id, not
    # hostname:port — key rotation must not mint a new peer. The state holder
    # is created here so /health names "mesh attach failed" distinctly from
    # "no mesh configured" no matter which path attach() takes.
    from . import mesh_attach
    mesh_state = mesh_attach.MeshAttachState()
    mesh_target = None
    try:
        mesh_target = mesh_attach.resolve_mesh_target()
        if mesh_target is None:
            mesh_state.mark_absent()
    except ValueError as e:
        # Misconfiguration is a named degradation, never a boot failure: the
        # node still serves loopback; the health surface says why it is not
        # on the mesh (mesh_attach.resolve_mesh_target documents the env).
        mesh_state.mark_failed(f"mesh_attach_misconfigured: {e}")

    if mesh_target is not None and early_port:
        # DR-2: realm+daemon_id IS the identity — the ed25519 key proves
        # possession at the relay door but never names the node, and the
        # loopback hostname:port describes the tunnel's termination, not the
        # node. This must equal MeshPeer.node_id for the same daemon.
        node_id = mesh_target.node_id
    elif early_port:
        node_id = f"{_machine_name(host_id)}:{int(early_port)}"
    else:
        node_id = None

    # One journal line per mutating request and per auth refusal, with source
    # address and principal name — the same audit trail hostd writes (see
    # request_log.py). The principal table is shared with the router's gate
    # so a logged name is the name the gate resolved, and vice versa.
    from .fleet_auth import principals_from_env
    node_principals = principals_from_env(
        file_var="LIVESTACK_NODE_TOKENS_FILE",
        inline_var="LIVESTACK_NODE_TOKENS",
        log=lambda m: print(m, flush=True))
    from . import request_log
    request_log.attach(
        app,
        principal_for=lambda headers: request_log.principal_label(
            headers.get("authorization"), node_principals))

    app.include_router(
        build_router(manager, coordinator, Capability(kind=kind, host_id=host_id),
                     gpu_call, device_meter=device_meter, activation_tracker=tracker,
                     activation_observer=observer,
                     readiness=readiness, device_id=device_id,
                     in_flight=in_flight, node_id=node_id, inventory=inventory,
                     identity_node_id=os.environ.get("LIVESTACK_IDENTITY_NODE_ID"),
                     benchday_host_id=os.environ.get("BENCHDAY_HOST_ID"),
                     node_principals=node_principals,
                     subsystems={"mesh": mesh_state.snapshot},
                     launch=launch),
        prefix=prefix,
    )

    _publish_planned_service(units)

    # Report for duty. This is what makes starting a model server the ONLY
    # action required to be arbitrated — no LIVESTACK_PEERS edit, no broker
    # restart. The port is the one fact the broker cannot infer (a POST shows
    # it the source address, not the listening port), and the caller already
    # has it because it is about to pass the same number to uvicorn.
    #
    # No port ⇒ no registration, silently-but-once. A node embedded in someone
    # else's server is still perfectly usable as a seeded peer; refusing to
    # start over it would be worse than not announcing.
    resolved_port = early_port
    if os.environ.get("LIVESTACK_REGISTER", "1") != "0" and resolved_port:
        from .announce import start_registrar
        # The HOST a node announces itself at. Loopback is right for the host
        # broker on the same machine and WRONG for a fleet broker on another —
        # it would register a peer it can never reach, and the peer would sit
        # `suspect` forever with a connect error, looking like a dead node
        # rather than a misconfigured address.
        #
        # A node cannot infer this: it does not reliably know its own mesh
        # address, and the URL is the one fact the broker cannot learn from the
        # POST (which shows it a source address, not a listening port). So it is
        # the operator's to state, and the default keeps single-machine
        # deployments working with nothing set.
        #
        # SCHEME-AWARE: a mesh-attached node announces its mesh name, and ALSO
        # its http URL unless `LIVESTACK_NODE_HOST` is itself the daemon_id —
        # see `announce_targets`.
        from .announce import node_operation_id, node_region, node_scope
        for announced, probe_url in announce_targets(
                mesh_target, prefix, int(resolved_port),
                os.environ.get("LIVESTACK_NODE_HOST")):
            start_registrar(
                announced,
                host_id=host_id, kind=kind,
                # Where this machine is. Announced, not inferred: see
                # `announce.node_region` for why a measured distance cannot answer
                # it and why a caller must treat unknown as excluded.
                region=node_region(),
                # Who this node is pooled for, as the operator or the enrolling
                # hub stated it (`LIVESTACK_NODE_SCOPE`). Absent announces no
                # scope, which is the fleet default: pooled for everyone.
                scope=node_scope(),
                # The create that paid for this box, if one did. It is what turns
                # "a node appeared" into "THIS operation succeeded" — see
                # `announce.node_operation_id`.
                operation_id=node_operation_id(),
                interval_s=float(os.environ.get("LIVESTACK_REGISTER_INTERVAL", "30")),
                probe_url=probe_url,
            )

    # Mesh attach (Phase 6 of the meshlink backbone): the facade exists as an
    # ASGI app now — attach outbound so brokers and callers can dial this node
    # through the relay at its announced mesh URL. The attach loop runs on
    # background threads and reports through mesh_state: it NEVER blocks this
    # function and NEVER stops the loopback facade. A failed attach is a named
    # degradation on /health; absence (mesh not configured) stays "absent".
    # The outbound port terminates every tunnel stream as one loopback HTTP
    # request, so the facade need not be bound yet — no stream arrives before
    # the broker learns the peer, and the announce is gated on the loopback
    # self-probe.
    if mesh_target is not None and resolved_port:
        try:
            from . import relay_control
            relay_config = relay_control.RelayConfig.from_env(
                log=lambda m: print(m, flush=True))
            mesh_attach.start_mesh_attach(
                f"http://127.0.0.1:{int(resolved_port)}",
                relay_config=relay_config,
                daemon_id=mesh_target.daemon_id,
                state=mesh_state,
                log=lambda m: print(m, flush=True))
        except Exception as e:  # noqa: BLE001 - attach failure never boot-blocks
            mesh_state.mark_failed(f"mesh attach start failed: {e}")
            print(f"[livestack] mesh attach could not start — serving loopback "
                  f"only, health surface names the failure: {e}", flush=True)

    if preload is not None:
        _start_preload(preload, manager=manager, gpu_call=gpu_call,
                       facade_url=(f"http://127.0.0.1:{int(resolved_port)}{prefix}"
                                   if resolved_port else None))

    _start_idle_sweep(manager, gpu_call=gpu_call, idle_seconds=idle_seconds,
                      in_flight=in_flight)
    return manager, coordinator


def _start_idle_sweep(manager, *, gpu_call, idle_seconds, in_flight=None,
                      log: Callable[[str], None] = print,
                      sleep: Callable[[float], None] = time.sleep):
    """Drive ``manager.maybe_evict()`` on a daemon thread. attach() owns this.

    ``ModelManager`` documents eviction as "driven by the server's idle loop",
    and attach() builds the manager with ``idle_seconds`` — but nothing called
    it unless the server wrote its own loop. The image worker did not: on
    2026-10-01 klein-0 stayed resident 48+ min after its last job at 21:57 EDT
    with ``idle_seconds=900``, and a resident unit that never leaves is a unit
    that reloads (a 16 GB host-RAM spike) on no schedule anyone chose.

    Through ``gpu_call`` because eviction is GPU-thread only: it must never race
    an in-flight GPU op. Skipped while the server counts work in flight. A
    failure is logged once per distinct message and never stops the loop or
    the node. ``idle_seconds <= 0`` means units never idle-evict: no thread.
    """
    if not idle_seconds or idle_seconds <= 0:
        return None
    interval = max(0.25, min(idle_seconds / 4.0, 30.0))
    seen = set()

    def _run() -> None:
        while True:
            sleep(interval)
            try:
                if in_flight is not None and int(in_flight()) > 0:
                    continue
                gpu_call(manager.maybe_evict)
            except Exception as e:  # noqa: BLE001 - a sweep failure must not kill the node
                text = f"{type(e).__name__}: {e}"
                if text not in seen and len(seen) < 64:
                    seen.add(text)
                    log(f"[livestack] idle sweep failed (node keeps serving): {text}")

    thread = threading.Thread(target=_run, name="livestack-idle-sweep", daemon=True)
    thread.start()
    return thread


def _start_preload(preload, *, manager, gpu_call, facade_url: Optional[str],
                   answers: Optional[Callable[[str], bool]] = None,
                   log: Callable[[str], None] = print,
                   sleep: Callable[[float], None] = time.sleep,
                   attempts: int = 30, interval_s: float = 2.0):
    """Warm a node's units once it is reachable, on a thread of its own.

    **The deadlock this exists to break.** A node that loads its model inside
    its web framework's startup hook does not bind its port until the load
    returns. It therefore cannot be snapshotted, so the broker never learns
    which kinds it hosts — and `admit` for an unknown kind is a REFUSAL, by
    design, because a refusal and an outage must not look alike. Measured on
    node-b, 2026-09-18: polytts called `manager.ensure("qwen")` from its
    startup hook, the local broker answered
    `defer polytts-708943429 (unknown kind)`, and the process sat with no
    listener, no sockets and no CPU. The fleet saw `mia`, connection refused,
    for forty-six hours. Nothing was broken except the order.

    Warming after the bind breaks the cycle at the only place it can be broken:
    the node becomes reachable, the registrar's announce is backed by a facade
    that answers, the broker snapshots it and learns its kinds, and the warm
    then asks for admission of something the planner has heard of.

    A node is `ready: false` in the meantime, which the fleet view already
    models and `fleet_rank` already filters on — so an unwarmed node is not
    chosen, rather than chosen and slow.
    """
    from .announce import facade_answers

    answers = answers or facade_answers

    def _warm_one(item) -> None:
        # A CALLABLE runs as it is, on this thread. A NAME is marshalled with
        # `gpu_call`, because the framework is the one deciding where that load
        # happens.
        #
        # The difference is not a style choice, it is a deadlock. A node's GPU
        # executor is normally a single worker — Metal thread affinity and MPS
        # both require it — and a caller's own warm thunk marshals to that same
        # executor. Wrapping it means `gpu_call(thunk)` occupies the one worker
        # and the thunk then submits to the same pool and waits for a worker
        # that will never come. Measured on node-a, 2026-09-18:
        # polytts warmed through `_gpu_executor.submit(...).result()`, the
        # preload thread hung on the first load, nothing ever became resident
        # and every /tts after it queued behind the wedged worker — a TTS node
        # that answered /health with 200 and synthesized nothing at all.
        if callable(item):
            item()
            return
        gpu_call(lambda: manager.ensure(item))

    items = ([preload] if callable(preload) or isinstance(preload, str)
             else list(preload))

    def _run() -> None:
        # Wait for our own front door. Bounded: a server that never binds has a
        # problem this thread cannot fix, and a warm thread spinning forever
        # against it would hide that.
        if facade_url:
            for _ in range(attempts):
                if answers(facade_url):
                    break
                sleep(interval_s)
            else:
                log(f"[livestack] preload gave up: {facade_url} never answered")
                return
        for item in items:
            name = getattr(item, "__name__", item)
            try:
                _warm_one(item)
                log(f"[livestack] preloaded {name}")
            except Exception as e:  # noqa: BLE001 - a failed warm must not kill the node
                # Deliberately not fatal. A node that cannot warm is a node
                # that reports `ready: false` and is not chosen; a node that
                # exits takes its whole surface with it, including the
                # endpoints that would have said why.
                log(f"[livestack] preload of {name} failed: {e}")

    t = threading.Thread(target=_run, name="livestack-preload", daemon=True)
    t.start()
    return t
