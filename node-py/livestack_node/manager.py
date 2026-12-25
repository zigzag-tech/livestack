"""ModelManager — Harmony's per-process *local executor* of model residency.

This is the seam shared by polyasr and polytts (which each used to embed a
mirrored copy as ``AsrModelManager`` / ``ModelManager``). The manager owns the
**side-effects** — model load/unload, the functional health-probe inference, the
idle clock — while the **decisions** (what to evict/load/recover, the resident-set
state machine, idle math, per-unit recover rate-limit) are delegated to a pure
Rust planner (``livestack_shared::residency``) exposed via the ``shared_py``
extension. One brain, shared by Python (here) and future TS services; no parallel
implementation to drift.

The default :class:`~livestack_node.coordinator.LocalCoordinator` reproduces today's
in-process discipline exactly (COLOAD + idle-evict), so a server that swaps its
embedded manager for this one sees no behavioural change. A ``LivestackCoordinator``
(shipped by livestack, never imported here) implements the same seam to arbitrate
VRAM across processes via the lease broker.

All load/unload calls must run on a single GPU executor thread, exactly like the
servers do today; the manager's light ``_guard`` only protects its own bookkeeping.
"""
from __future__ import annotations

import enum
import gc
import inspect
import time
import threading
from contextlib import contextmanager
from typing import Callable, Mapping, Optional

from .freeing import trim_ram

try:
    from shared_py import Planner as _Planner
except ImportError as _e:  # pragma: no cover - environment misconfiguration
    raise ImportError(
        "livestack_node requires the compiled `shared_py` residency planner (the Rust "
        "decision core). Build it into this venv:\n"
        "  cd ~/livestack/shared-py && VIRTUAL_ENV=\"$VIRTUAL_ENV\" "
        "PYO3_PYTHON=\"$(command -v python)\" python -m maturin develop --release"
    ) from _e


class ResidencyPolicy(enum.IntEnum):
    """Per-unit static policy. Wire ints match ``shared`` + the gRPC proto."""
    HARD_PIN = 0    # fleet guarantees >= min_resident warm; never evict the last one
    SOFT_PIN = 1    # preferred-warm, evictable under pressure
    UNPINNED = 2    # pure demand-driven (default)


def _accepts(fn, name: str) -> bool:
    """Does this callable declare `name` (or **kwargs)?

    `Coordinator` is a Protocol other projects implement, so an argument they
    never declared must not be forced on them."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return (name in params
            or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()))


def _accepts_device(fn) -> bool:
    return _accepts(fn, "device")


class ManagedUnit:
    """A loadable model unit.

    loader() -> the loaded model object(s) (opaque to the manager).
    freer()  -> backend-specific GPU/Metal cache free (e.g. free_cuda/free_mlx).

    ``footprint``/``residency_policy``/``min_resident``/``min_residency_s``/
    ``reload_cost``/``priority`` are declarative metadata the coordinator
    reports to the broker; they do not change local behaviour.
    """

    def __init__(self, name: str, loader: Callable[[], object],
                 freer: Callable[[], None],
                 footprint: "int | Mapping[str, float]" = 0,
                 residency_policy: ResidencyPolicy = ResidencyPolicy.UNPINNED,
                 min_resident: int = 0,
                 health_check: "Optional[Callable[[object], bool]]" = None,
                 spread_group: str = "",
                 attributes: "Optional[dict]" = None,
                 # Unit economics, declared by the operator (the harmony-llm unit
                 # file). None = undeclared: /residence omits the field and the
                 # broker keeps its own defaults, so a node that declares
                 # nothing is byte-for-byte the node it was. Declared, they
                 # reach the planner: a young 27B whose measured reload is ~50 s
                 # is protected for that long and stops being evicted by a
                 # 0.6 B embedder that happens to ask during the load.
                 min_residency_s: "Optional[float]" = None,
                 reload_cost: "Optional[float]" = None,
                 priority: "Optional[int]" = None,
                 # WHOLE-DEVICE claim: the unit is charged the device's entire
                 # capacity and is admitted only when every other tenant can
                 # leave (an engine that sizes its cache to whatever VRAM is
                 # free). Reported to the broker; the planner enforces it.
                 exclusive_device: bool = False,
                 # WHICH ENGINE serves this unit ("vllm", "strata", ...) and the
                 # revision it is pinned to. Reported for the broker's ledger
                 # record only — never a requestable attribute.
                 engine: str = "",
                 engine_rev: str = ""):
        self.name = name
        self._loader = loader
        self._freer = freer
        # Measured-and-cached bytes (0 = unknown). An int is VRAM, as it always
        # was; a dict is a resource VECTOR ({"vram_bytes": N, "ram_bytes": M})
        # for units that also pin host RAM — a Strata server's weights live in
        # host memory, and planning only their VRAM is how a host swaps.
        self.footprint = footprint
        # The engine's own startup report (`vllm_startup.MeasuredCost.to_json()`
        # or `Unknown.to_json()`), set by the node after a load. None = never
        # measured: the footprint above is then a declared prior.
        self.measured_cost: "Optional[dict]" = None
        # Where `footprint` came from. "declared" until a node deliberately
        # adopts a measurement as its admission number.
        self.footprint_source: str = "declared"
        # Node-specific facts for /residence (e.g. the demand log's counters).
        self.extra_report: "Optional[Callable[[], dict]]" = None
        self.residency_policy = residency_policy
        self.min_resident = min_resident
        self.min_residency_s = min_residency_s
        self.reload_cost = reload_cost
        self.priority = priority
        self.exclusive_device = exclusive_device
        self.engine = engine
        self.engine_rev = engine_rev
        # Contention class reported to the broker. Units in one group are
        # alternatives for the same work; the planner charges for co-residence
        # in proportion to the demand waiting for each, so alternating traffic
        # separates them without anything declaring that it should.
        self.spread_group = spread_group
        # Declarative description of the unit ({"class":"llm","params_b":27}),
        # reported to the broker so a request can state a NEED instead of a name.
        self.attributes = dict(attributes or {})
        # Optional FUNCTIONAL liveness probe: given the loaded model, returns True
        # iff the unit is actually producing correct output. This is the signal a
        # heartbeat / process-alive / `/health` check cannot give — a unit can be
        # resident and answering health checks yet silently emit garbage (e.g. an
        # ASR partial path that returns empty after long uptime). None = no probe.
        self.health_check = health_check
        self.model: object = None
        self.loaded_at: Optional[float] = None
        # The device this unit is resident on, when the planner assigned one.
        self.device: Optional[str] = None
        try:
            self.loader_takes_device = _accepts_device(loader)
        except (TypeError, ValueError):       # builtins / C callables
            self.loader_takes_device = False

    @property
    def loaded(self) -> bool:
        return self.model is not None

    @property
    def vram_bytes(self) -> int:
        """The DEVICE-scoped part of ``footprint``, as the number it used to be.

        The Rust residency planner's budget is VRAM alone; host-scoped
        dimensions (`ram_bytes`) live in the vector and are planned by the
        broker's host pool, not by this process."""
        fp = self.footprint
        if isinstance(fp, Mapping):
            return int(fp.get("vram_bytes", 0) or 0)
        return int(fp or 0)

    def check_health(self) -> "Optional[bool]":
        """Run the functional liveness probe. Returns None when the unit is not
        loaded or has no probe (health unknown / not applicable), otherwise the
        probe's verdict. A probe that raises counts as unhealthy (False) — a
        crashing probe is itself a degradation signal."""
        if self.model is None or self.health_check is None:
            return None
        try:
            return bool(self.health_check(self.model))
        except Exception:
            return False

    def load(self, device: "Optional[str]" = None,
             budget: "Optional[dict]" = None) -> object:
        """Load, optionally onto a device the PLANNER chose.

        A loader that declares a `device` parameter is told where to load; one
        that does not is called as before. That introspection is what lets a
        node stop pinning itself to a card in its service config: the planner
        can only place what it is allowed to place, and a node that decided its
        own device via CUDA_VISIBLE_DEVICES has already made the decision the
        planner exists to make.
        """
        if self.model is None:
            kwargs = {}
            if self.loader_takes_device:
                kwargs["device"] = device
            if _accepts(self._loader, "budget"):
                kwargs["budget"] = budget
            self.model = self._loader(**kwargs) if kwargs else self._loader()
            self.loaded_at = time.monotonic()
            self.device = device
        return self.model

    def unload(self) -> None:
        self.model = None
        self.loaded_at = None
        self.device = None
        gc.collect()
        self._freer()
        trim_ram()


class ModelManager:
    """Resident-unit side-effects (load/unload/probe) over a pure Rust planner.

    Policy/decisions are delegated to a Coordinator (which, locally, drives the
    Rust planner). GPU-thread only beyond the bookkeeping guard.

    The public surface (``ensure`` / ``touch`` / ``unload_now`` / ``maybe_evict`` /
    ``recover`` / ``maybe_recover_degraded`` / ``status`` / ``resident`` /
    ``last_used``) is a strict superset of the servers' current ``AsrModelManager``
    so callers migrate unchanged.
    """

    def __init__(self, units: dict[str, ManagedUnit], idle_seconds: int,
                 coload: bool = True, coordinator: "Coordinator | None" = None,
                 activation_observer: "Optional[object]" = None,
                 log: Callable[[str], None] = print):
        self.units = units
        self.idle_seconds = idle_seconds
        self.last_used = time.monotonic()
        # Optional per-op activation-measurement scope (livestack_node.ActivationObserver):
        # run() brackets the GPU op with observer.begin/end to learn the unit's peak
        # activation exactly. None => run() is a plain ensure()+call.
        self._act_observer = activation_observer
        # The most recently ``ensure``d unit — i.e. the one a caller is about to run
        # (servers call ensure(name) immediately before executing that unit's GPU op,
        # serialized on their GPU thread). This is a far more faithful "what is
        # actually executing" signal than which units hold a residence lease, so the
        # activation sampler attributes the peak-allocation high-water to it.
        self._last_ensured: Optional[str] = None
        self._guard = threading.Lock()
        self._log = log
        # How many times each unit has been evicted. A caller that was admitted
        # while a unit was resident compares this before loading it again: an
        # eviction since then (a lease drain, the idle sweep) voids that admission.
        self.evictions: dict[str, int] = {}
        # The Rust decision core. State (resident set, recover rate-limit) lives in
        # the planner; the host only executes the side-effects it returns.
        self._planner = _Planner([
            (name, u.vram_bytes, int(u.residency_policy), int(u.min_resident),
             u.health_check is not None)
            for name, u in units.items()
        ])
        # Local import to avoid a cycle; LocalCoordinator only references manager primitives.
        from .coordinator import LocalCoordinator
        self.coordinator = coordinator or LocalCoordinator(coload=coload)
        self.coordinator.bind(self)

    # --- primitives the coordinator drives (caller holds _guard, GPU thread) ------
    def _load(self, name: str, device: "Optional[str]" = None,
              budget: "Optional[dict]" = None) -> object:
        unit = self.units[name]
        obs = self._act_observer
        if obs is not None and not unit.loaded and hasattr(obs, "measure_load"):
            # Learn what this load leaves resident (ActivationObserver.measure_load):
            # the planner's footprint becomes a measurement, not the declared prior.
            model = obs.measure_load(name, lambda: unit.load(device, budget))
        else:
            model = unit.load(device, budget)
        self._planner.commit_loaded(name)
        self._log(f"[harmony] loaded {name} (resident={self._planner.resident()})")
        return model

    def _evict(self, name: str) -> None:
        self.units[name].unload()
        self._planner.commit_evicted(name)
        self.evictions[name] = self.evictions.get(name, 0) + 1
        self._log(f"[harmony] evicted {name} (resident={self._planner.resident()})")

    def _reload(self, name: str) -> object:
        """Evict (if resident) then load — the unit-level self-heal for a
        functionally degraded model. Cheaper than a process restart and the unit
        of recovery the broker reasons about (same mechanism as warm-floor
        reload). Caller holds ``_guard``; GPU thread."""
        evict, load = self._planner.plan_recover_one(name)
        for n in evict:
            self._evict(n)
        model = None
        for n in load:
            model = self._load(n)
        return model

    # --- public surface (parity with AsrModelManager) -----------------------------
    def ensure(self, name: str, device: "Optional[str]" = None,
               budget: "Optional[dict]" = None) -> object:
        """Make ``name`` resident, returning its model, per the coordinator's policy.
        Resets the idle timer. GPU-thread only.

        ``device`` is the placement the planner chose. It is passed through to
        the loader for units that accept one and ignored by every unit that does
        not, so a single-device node behaves exactly as before."""
        if not self._planner.known(name):
            raise KeyError(f"unknown unit: {name}")
        with self._guard:
            # `Coordinator` is a Protocol other projects implement. Passing an
            # argument their `acquire` never declared would break them at the
            # seam, so the assignment is offered only where it is accepted.
            model = (self.coordinator.acquire(name, device=device, budget=budget)
                     if _accepts(self.coordinator.acquire, "budget")
                     else self.coordinator.acquire(name, device=device)
                     if _accepts(self.coordinator.acquire, "device")
                     else self.coordinator.acquire(name))
            self.last_used = time.monotonic()
            self._last_ensured = name
            return model

    @contextmanager
    def run_scope(self, name: str):
        """``with manager.run_scope(name) as model: ...`` — make ``name`` resident and
        bracket the block with the activation observer: it resets the device peak counter
        on entry and, on exit, attributes (peak − measured resident baseline) to ``name``
        as its exact per-op activation, which the Harmony planner reserves so the unit
        never OOMs at its runtime peak. Callers MUST serialize GPU ops (polyasr
        ``_transcribe_lock`` / polytts single-thread executor already do); the observer
        keeps one in-flight baseline. With no observer wired this is a plain ``ensure``.
        GPU-thread only."""
        model = self.ensure(name)
        obs = self._act_observer
        if obs is None:
            yield model
            return
        obs.begin(name)
        try:
            yield model
        finally:
            obs.end(name)

    def run(self, name: str, thunk: "Callable[[object], object]"):
        """Thunk form of :meth:`run_scope`: ``manager.run(name, lambda model: ...)``."""
        with self.run_scope(name) as model:
            return thunk(model)

    def touch(self) -> None:
        """Reset the idle timer without (re)loading. Called on every active frame so
        a live session is never idle-evicted."""
        self.last_used = time.monotonic()

    def unload_now(self) -> list[str]:
        """Force-evict ALL resident units now, regardless of idle time. For hand-off."""
        with self._guard:
            evicted = self._planner.resident()      # sorted
            for name in evicted:
                self._evict(name)
            self.coordinator.on_release_all(evicted)
            if not evicted:
                trim_ram()
            return evicted

    def maybe_evict(self) -> bool:
        """Idle sweep, per coordinator policy. GPU-thread only."""
        with self._guard:
            return self.coordinator.idle_sweep()

    def recover(self, name: str) -> object:
        """Evict+reload ``name`` and notify the coordinator — the explicit
        unit-level self-heal for a functionally degraded model. Returns the
        reloaded model. GPU-thread only."""
        if not self._planner.known(name):
            raise KeyError(f"unknown unit: {name}")
        with self._guard:
            model = self._reload(name)
            self._planner.mark_recovered(name, time.monotonic())
            self.last_used = time.monotonic()
            self.coordinator.on_degraded(name)
            return model

    def maybe_recover_degraded(self, min_interval: float = 0.0) -> list[str]:
        """Functional-liveness sweep: for each resident unit that carries a
        ``health_check``, verify it and evict+reload any that report unhealthy.
        This catches the failure a heartbeat / ``/health`` probe cannot — a unit
        that is resident and process-alive yet silently produces wrong/empty
        output. Per-unit rate-limited by ``min_interval`` so a unit that reloads
        still-broken cannot hot-loop. Returns the names recovered. GPU-thread only.

        The driver (cadence + the unit-specific probe) lives in the server, exactly
        like ``maybe_evict`` is driven by the server's idle loop — polycore stays
        device-agnostic; it owns only the mechanism. The decision (which degraded
        units to reload, subject to the rate-limit) is the planner's."""
        with self._guard:
            candidates = self._planner.probe_candidates()
        # Probe each candidate's own inference OUTSIDE the guard so a slow probe
        # doesn't block status() reads. False == degraded; None/True == skip.
        degraded = [n for n in candidates if self.units[n].check_health() is False]
        if not degraded:
            return []
        recovered: list[str] = []
        with self._guard:
            now = time.monotonic()
            to_reload = self._planner.plan_recover(degraded, now, min_interval)
            rate_limited = set(degraded) - set(to_reload)
            for name in rate_limited:
                self._log(f"[harmony] {name} degraded but recover rate-limited")
            for name in to_reload:
                self._reload(name)
                self._planner.mark_recovered(name, now)
                self.last_used = now
                self.coordinator.on_degraded(name)
                recovered.append(name)
        return recovered

    def request_evict(self, name: str) -> None:
        """Broker/operator -> 'please unload ``name``', honoured per coordinator
        policy (e.g. pins are kept). GPU-thread only."""
        with self._guard:
            self.coordinator.on_evict_request(name)

    @property
    def resident(self) -> set[str]:
        return set(self._planner.resident())

    @property
    def last_ensured(self) -> Optional[str]:
        """The unit most recently made resident via :meth:`ensure` — the node's best
        signal for which unit is currently executing on the GPU (see ``__init__``)."""
        return self._last_ensured

    # Back-compat alias: coordinators (LocalCoordinator, livestack's
    # LivestackCoordinator) were written against the manager's old private
    # ``_resident`` set. The state now lives in the Rust planner; expose a
    # read-only, planner-backed view so those coordinators keep working
    # unchanged (membership / iteration / emptiness / sorted — never mutated
    # directly; writes go through _load/_evict).
    @property
    def _resident(self) -> set[str]:
        return set(self._planner.resident())

    def status(self) -> dict:
        resident = self._planner.resident()
        return {
            "resident": resident,
            "coload": getattr(self.coordinator, "coload", None),
            "idle_seconds": self.idle_seconds,
            "idle_for": (round(time.monotonic() - self.last_used, 1)
                         if resident else None),
            "units": list(self.units.keys()),
        }
