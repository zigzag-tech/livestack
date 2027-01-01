"""A local LLM as a YakGrid unit.

The point of routing an LLM through YakGrid rather than letting it hold VRAM
statically: on a box that also serves ASR and TTS, the LLM is the largest
resident and the most interruptible. YakGrid can shed it when someone is
dictating and bring it back when they stop. A bare `vllm serve` cannot be shed —
it owns the card until someone kills it.

Shape: vLLM runs as a SUBPROCESS, and the ManagedUnit's loader/freer start and
stop it. That is what makes eviction real — terminating the process is the only
way to return its VRAM to the driver, because the memory belongs to that process
(same reason the broker has a `reclaim` lever it cannot exercise itself).

This process holds no GPU memory of its own; it is a facade plus a proxy.
"""
from __future__ import annotations

import asyncio
import os
import json
import math
import re
import shlex
import signal
import subprocess
import threading
import time

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from livestack_node import drains as _drains
from livestack_node import request_log as _request_log
from livestack_node.decisions.simple_jev import SimpleJevError, classify as simple_jev_classify
from livestack_node.demand_log import (LoadTimes, SpeedStats, UnitCostStore, UsageTail,
                                       demand_log_from_env, owner_namespace,
                                       requirement_hash)
from livestack_node.preferences import (PreferenceError as _PreferenceError,
                                        parse_preference_list as _parse_prefer,
                                        preference_key as _preference_key)
from livestack_node.vllm_startup import (REQUIRED as _STARTUP_REQUIRED, StartupCapture,
                                         composition_hash, key_from_launch)

# THE ENGINE SEAM (examples/yakgrid-llm/engines/): what it takes to drive one
# unit's engine — argv/env/ready/measure/stop and the launch-line attributes —
# lives behind `engine_for(spec)`. This module keeps routing, admission, the
# queue and forwarding, engine-blind. The package sits beside this file, so a
# script-style load (tests exec this module by path) must find it on the path.
import sys as _sys
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in _sys.path:
    _sys.path.insert(0, _HERE)
from engines import engine_for as _engine_for          # noqa: E402
import prefix_prime as _prefix                         # noqa: E402
from engines import model_dialect as _model_dialect      # noqa: E402
from engines import can_think_off                         # noqa: E402
from engines import vllm as _vllm_engine               # noqa: E402
from engines import NoRoom as _NoRoom                  # noqa: E402
from selection import unit_inventory as _unit_inventory  # noqa: E402
from fleet_embed import (AmbiguousEmbedder, attrs_meet, embed_nodes as _embed_nodes,  # noqa: E402
                         fetch_fleets as _fetch_fleets, pick as _pick_embed,
                         pick_all as _pick_embed_all, EmbedView as _EmbedView)
from service_history import ServiceHistory   # noqa: E402
from bounded_text import bounded_text as _bounded_text   # noqa: E402
from unit_queue import QueueReceipt as _QueueReceipt   # noqa: E402
from unit_queue import validate_short_slots as _short_slots   # noqa: E402
from unit_queue import Queues as _Queues, QueueFull as _QueueFull, wait_budget as _wait_budget   # noqa: E402
from unit_queue import URGENCY_FIELD as _URGENCY_FIELD, urgency_of as _urgency_of   # noqa: E402
from unit_queue import queue_for_urgency as _queue_offer, view_for_urgency as _as_seen_by   # noqa: E402
from fleet_route import (ROUTED_HEADER as _ROUTED_HEADER, SUPPORTED_CONTRACT as _SUPPORTED_CONTRACT,  # noqa: E402
                         RouteFailed as _RouteFailed, choose as _fleet_choose,
                         CallerGone as _CallerGone, while_connected as _while_connected,
                         post_embedding as _post_embedding,
                         discard_response as _discard_response, discard_routed as _discard_routed,
                         fleet_view as _fleet_view, mark_cold as _mark_cold, warm_elsewhere as _warm_elsewhere_in,
                         new_request_id as _new_request_id, parse_routed as _parse_routed,
                         route_row as _route_row,
                         send_routed as _send_routed, served_by as _served_by, view_age_s as _view_age_s,
                         wants_fleet_route as _wants_fleet_route,
                         with_recent as _with_recent, absent_since as _absent_since,
                         DEFAULT_EXPECTED_TOKENS as _DEFAULT_EXPECTED_TOKENS,
                         OUTAGE_REMEMBER_S as _OUTAGE_REMEMBER_S)
from livestack_node.fleet_rank import (SLOW_DECODE_TOK_S as _SLOW_DECODE_TOK_S,  # noqa: E402
                                       below_floor as _below_floor, current_decode as _current_decode,
                                       slow_answer_s as _slow_answer_s)
from livestack_node.requirements import declared_only as _declared_only  # noqa: E402

HOST_ID = os.environ.get("YAKGRID_LLM_HOST_ID", "node-a")
MODEL = os.environ.get("YAKGRID_LLM_MODEL", "Qwen/Qwen3-8B")
NODE_PORT = int(os.environ.get("YAKGRID_LLM_PORT", "8188"))
VLLM_PORT = int(os.environ.get("YAKGRID_LLM_VLLM_PORT", "8189"))
GPU_FRACTION = os.environ.get("YAKGRID_LLM_GPU_FRACTION", "0.60")
MAX_MODEL_LEN = os.environ.get("YAKGRID_LLM_MAX_MODEL_LEN", "")
CUDA_DEVICE = os.environ.get("YAKGRID_LLM_CUDA_DEVICE", "1")

# MORE THAN ONE MODEL, ONE PER UNIT.
#
# A node used to serve exactly one model, so "which model" and "which card" were
# the same question and both were answered in a systemd file. That is the
# decision YakGrid exists to make: with two models declared as two units, the
# planner places them, and a workload that alternates between them settles them
# one per card because sharing would thrash (livestack planner `_contention_cost`).
#
#   YAKGRID_LLM_UNITS='[{"name":"llm_title","model":"ibm-granite/granite-4.2-8b",
#                        "port":8189,"footprint_gb":18,"gpu_fraction":"0.85"},
#                       {"name":"llm_judge","model":"cyankiwi/gemma-4-26B-A4B-it-AWQ-4bit",
#                        "port":8191,"footprint_gb":15,"gpu_fraction":"0.62"}]'
#
# Unset => exactly one unit named "llm" from the single-model variables above,
# so an existing deployment is byte-for-byte unchanged.
#
# Prefer YAKGRID_LLM_UNITS_FILE for a systemd deployment: systemd processes
# quotes in `Environment=`, which silently mangles inline JSON — the value
# arrives with its property-name quotes stripped and json.loads fails at
# `line 1 column 3`. A file has no such rules.
_UNITS_FILE = os.environ.get("YAKGRID_LLM_UNITS_FILE", "").strip()
_UNITS_ENV = os.environ.get("YAKGRID_LLM_UNITS", "").strip()
if _UNITS_FILE:
    with open(_UNITS_FILE, "r", encoding="utf-8") as _fh:
        _UNITS_ENV = _fh.read().strip()
IDLE_EVICT_SECONDS = int(os.environ.get("YAKGRID_LLM_IDLE_EVICT_SECONDS", "900"))
# Extra words for the `vllm serve` argv, split with shlex so quoted values
# survive ("--max-num-seqs 32 --dtype bfloat16"). Empty by default; model swaps
# (e.g. INT4 candidates needing --quantization) ride this instead of a code edit.
EXTRA_ARGS = shlex.split(os.environ.get("YAKGRID_LLM_EXTRA_ARGS", ""))
# Warm-on-start: after attach, pre-load the LLM so the first request does not
# eat the cold start. Any value but "0"/"false" means on; set "0" to debug
# cold-start behaviour without the preload racing your observation.
WARM_ON_START = os.environ.get("YAKGRID_LLM_WARM_ON_START", "1").strip().lower() not in {"0", "false"}
# Declared footprint. Qwen3-8B bf16 weights are ~16 GB; the rest is KV cache
# governed by GPU_FRACTION. The planner reconciles this against the live CUDA
# meter and uses the TIGHTER of the two, so an under-declaration here cannot
# cause an OOM grant — it would only make the planner over-optimistic until the
# meter corrects it.
FOOTPRINT = int(float(os.environ.get("YAKGRID_LLM_FOOTPRINT_GB", "17")) * (1 << 30))
# Units in one contention class are alternatives for the same sort of work. The
# planner charges for co-residence in proportion to the DEMAND waiting for each,
# so alternating traffic separates them and idle siblings cost nothing.
SPREAD_GROUP = os.environ.get("YAKGRID_LLM_SPREAD_GROUP", "llm")
# The kind this node advertises to livestack (see attach() below). Named here so
# _peer_at can ask "does that peer serve what I serve?" without re-spelling the
# literal, which is how the two would drift apart.
NODE_KIND = "llm"


# Added to every unit's vLLM port. THE reason two nodes can share one unit
# catalogue: a unit spec names a port, and two processes on one host cannot both
# bind it. With an offset per node, the SAME units file is declared by the node
# on card 0 and the node on card 1 — so every model is offered on every GPU and
# the planner actually has a choice of device.
#
# Without this, each node declares its own list, each unit exists on exactly one
# card in the planner's world, and "which model goes on which GPU" is decided in
# a service file again — the decision the planner exists to make.
PORT_OFFSET = int(os.environ.get("YAKGRID_LLM_PORT_OFFSET", "0"))


def _is_pooling(joined: str) -> bool:
    """Was this unit started to POOL (embed) rather than GENERATE? (engine fact;
    see engines/vllm.py — kept as the module-level entry tests pin)"""
    return _vllm_engine.is_pooling(joined)


def _adapters_for(spec: dict) -> "dict[str, tuple[str, int]]":
    """The LoRA adapters a unit is started with: name -> (path, rank).
    Engine-owned (a Strata serves adapters differently, or not at all)."""
    return _engine_for(spec).adapters(spec)


def _lora_launch_args(spec: dict) -> "list[str]":
    """The engine's adapter launch flags, or [] for an engine without any."""
    return _engine_for(spec).adapter_launch_args(spec)


def _attributes_for(spec: dict) -> dict:
    """A unit's attributes: declared, with the launch-line facts the ENGINE
    derives always winning (an attribute that lies is worse than one that is
    missing — see engines/*.py)."""
    attrs = _engine_for(spec).launch_attributes(spec)
    attrs["thinking_off"] = can_think_off(spec, attrs)
    return attrs


def _unit_specs() -> "list[dict]":
    if not _UNITS_ENV:
        return [{"name": "llm", "model": MODEL, "port": VLLM_PORT,
                 "footprint_gb": FOOTPRINT / (1 << 30), "gpu_fraction": GPU_FRACTION,
                 "max_model_len": MAX_MODEL_LEN, "extra_args": EXTRA_ARGS,
                 "residency": None, "attributes": {},
                 "engine": "vllm", "engine_rev": "", "ram_gb": 0.0,
                 "exclusive_device": False}]
    out = []
    for spec in json.loads(_UNITS_ENV):
        attributes = _attributes_for(spec)
        reserve = spec.get("short_slots", 0)
        if "short_slots" in spec:
            _short_slots(reserve, int(attributes.get("max_concurrent") or 1))
        if reserve and spec.get("engine") == "llamacpp":
            # llama-server accepts repeated flags. A late override would
            # separate the queue ceiling from the real slot count.
            capacity = (spec.get("attributes") or {}).get("max_concurrent")
            flags = shlex.split(spec.get("extra_args", "")) or EXTRA_ARGS
            if type(capacity) is not int or capacity < 1 or any(
                    f.split("=", 1)[0] in ("-np", "--parallel") for f in flags):
                raise ValueError("short_slots requires integer attributes.max_concurrent and no parallel override")
        out.append({
            "name": spec["name"],
            "model": spec["model"],
            "port": int(spec.get("port", VLLM_PORT)) + PORT_OFFSET,
            "footprint_gb": float(spec.get("footprint_gb", FOOTPRINT / (1 << 30))),
            # HOST RAM this unit pins — the weight a Strata maps stays in host
            # memory no matter what the card holds, and planning only its VRAM
            # is how a host swaps. Charged to the HOST pool, one pool behind
            # every card on the machine (planner `HOST_DIMS`).
            "ram_gb": float(spec.get("ram_gb", 0) or 0),
            # WHOLE-DEVICE claim: the engine sizes its cache to whatever VRAM
            # is free and refuses to start into a busy card. The planner charges
            # the device's entire capacity and admits it only when every other
            # tenant can leave. NOT requestable — how a unit runs is not what it
            # is.
            "exclusive_device": bool(spec.get("exclusive_device", False)),
            # WHICH ENGINE runs this unit ("vllm", "strata") and the rev it is
            # pinned to. The engine name is never an attribute a request can
            # require; both ride into the ledger record of what was loaded.
            # `engine_source` is the units file's PIN ({rev, sha256}): the
            # engine's `rev()` checks it against what is installed at startup.
            "engine": str(spec.get("engine") or "vllm"),
            "engine_rev": str(spec.get("engine_rev") or ""),
            "engine_source": dict(spec.get("engine_source") or {}),
            # Strata placement knobs (root checkout, `family/size` or a direct
            # .gguf path), read by engines/strata.py and ignored elsewhere.
            "strata_root": str(spec.get("strata_root") or ""),
            # How this unit's model spells "thinking off" (engines.model_dialect).
            # Dropped here, the key never reached a request (2026-12-01).
            "thinking_off": dict(spec.get("thinking_off") or {}),
            "strata_model": str(spec.get("strata_model") or ""),
            # A vLLM unit's own `vllm` executable (engines/vllm.py), for a model that
            # needs a newer vLLM than the node's venv; empty = the node's.
            "vllm_bin": str(spec.get("vllm_bin") or ""),
            # llama.cpp placement (engines/llamacpp.py): the server binary, the
            # GGUF and an optional vision projector.
            "llamacpp_bin": str(spec.get("llamacpp_bin") or ""),
            "gguf": str(spec.get("gguf") or ""),
            "mmproj": str(spec.get("mmproj") or ""),
            "gpu_fraction": str(spec.get("gpu_fraction", GPU_FRACTION)),
            "max_model_len": str(spec.get("max_model_len", MAX_MODEL_LEN) or ""),
            "extra_args": shlex.split(spec.get("extra_args", "")) or EXTRA_ARGS,
            "residency": spec.get("residency"),
            # Unit economics, declared by the operator: how long a fresh load
            # is protected (a 27B whose measured reload is ~50 s must not be
            # evicted 15 s in by a 0.6 B embedder), what a reload costs, and
            # this unit's claim on the card. All optional; absent keeps the
            # planner's defaults and the tier-derived priority, byte-for-byte.
            "min_residency_s": spec.get("min_residency_s"),
            "reload_cost": spec.get("reload_cost"),
            "priority": spec.get("priority"),
            # Operator intent, kept OUT of `attributes` on purpose: these say
            # which unit to pick and which to warm, not what a unit IS, and a
            # caller must never be able to require them.
            "default": bool(spec.get("default", False)),
            "warm_on_start": bool(spec.get("warm_on_start", False)),
            # What this unit IS, for requests that state a requirement rather
            # than a name. Carried verbatim to the broker; the planner compares,
            # it never interprets.
            "attributes": attributes,
            "short_slots": reserve,
            "adapters": dict(spec.get("adapters") or {}),
            # Label heads the classifier may apply to this unit's replies
            # (options.head); name -> .npz file.
            "decision_heads": dict(spec.get("decision_heads") or {}),
            # The unquantized model this one quantizes, as adapters name it; lets
            # the composer consider adapters on disk that no unit loads yet.
            "lora_base": spec.get("lora_base"),
        })
    if not out:
        raise RuntimeError("YAKGRID_LLM_UNITS is set but declares no units")
    return out


SPECS = {u["name"]: u for u in _unit_specs()}


def _selection_rank(name: str) -> "tuple[int, str]":
    """Stable order among units that ALL satisfy the same requirement.

    Not declaration order. `next(n for n in SPECS ...)` made the answer to
    "which unit serves an indifferent request?" depend on which line of
    llm-units.json someone happened to type first: invisible in the config,
    unmentioned in the docs, and silently different after a reformat. With two
    interchangeable 27Bs declared, that decides which one every caller that
    stated no preference gets.

    An operator names the default explicitly with `"default": true`; everything
    else falls back to the unit NAME, which is stable across edits. This only
    ever breaks TIES — a requirement has already been applied before this runs,
    so ranking can never hand back a unit that does not satisfy the request.
    """
    return (0 if SPECS[name].get("default") else 1, name)


# -- unit selection under `prefer` (design §4b.3) ----------------------------
#
# `prefer` ORDERS units that already satisfied the hard requirement; it never
# swaps anything on its own (a resident unit keeps answering — scenario "a
# request both satisfy does not swap") and it never invents a value. The
# receipt says what matched, so a selection record can show WHY a unit won.

def _max_concurrent(name: str) -> int:
    """What this unit's ENGINE admits at once (launch-line fact, design §4a).
    The queue below a saturated engine is bounded by this and nothing else."""
    try:
        return max(1, int(_attributes_for(SPECS[name]).get("max_concurrent") or 1))
    except Exception:
        return 1


def _prefer_key(name: str, prefer):
    """(sort key, receipt) for one unit under `prefer`.

    `preference_key` already returns the receipt (a clause-by-clause account of
    what matched, what was comparable, what was silent) — the ordering key is
    just it, with the stable default/name order as the tiebreak."""
    if not prefer:
        return (_selection_rank(name), None)
    key, receipt = _preference_key(_inventory_for(name), prefer)
    return ((key, _selection_rank(name)), receipt)


def _model_revision(name: str) -> str:
    return (f"measured:{_COMPOSITION[name][:19]}" if _COMPOSITION.get(name)
            else f"declared:{SPECS[name]['model']}")


def _inventory_for(name: str) -> dict:
    """One unit's `prefer` inventory. Speed measured on live requests wins over
    an offline-fitted cost row: it is newer and its sample count is real."""
    spec = SPECS[name]
    fitted = dict(_COSTS.load().get(_COMPOSITION.get(name, "")) or {})
    fitted.update(SPEED.summary(name))
    fitted.update(LOADS.summary(name))
    if spec.get("reload_cost") is not None:
        fitted.setdefault("reload_cost", spec["reload_cost"])
    revision = _model_revision(name)
    inventory = _unit_inventory(_attributes_for(spec), fitted, revision=revision)
    inventory["queue"] = _QUEUES.status(name, _max_concurrent(name))
    duration = _SERVICE_HISTORY.classifier_observation(name, revision)
    if duration is not None:
        inventory.setdefault("llm", {})["classifier_service_s"] = duration
    generation = _SERVICE_HISTORY.generation_observation(name, revision)
    if generation is not None:
        inventory.setdefault("llm", {})["bounded_generation_s"] = generation
    return inventory


def _ordered(prefer) -> "list[str]":
    return sorted(SPECS, key=lambda n: _prefer_key(n, prefer)[0])


def _expected_tokens(parsed_body: "dict | None") -> "int | None":
    """The answer length the caller allowed (`max_completion_tokens`, else
    `max_tokens`), or None. fleet_rank prices a cold unit by finish time, and
    a long answer is what repays a load on a faster host."""
    if not isinstance(parsed_body, dict):
        return None
    for key in ("max_completion_tokens", "max_tokens"):
        v = parsed_body.get(key)
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            return v
    return None


def _prefer_from(parsed_body: "dict | None") -> "list[dict]":
    """The request's `yakgrid_prefer` clauses (design §4b: same vocabulary as
    fleet_rank's `prefer`, in the body beside `yakgrid_requires`)."""
    if not isinstance(parsed_body, dict):
        return []
    return _parse_prefer(parsed_body.get("yakgrid_prefer"))

# coload=False means acquiring ONE unit evicts the others IN THIS PROCESS. That
# is right for a node with a single model, and wrong the moment a node declares
# several for one card: the broker's SOFT_PIN restore of unit A and its
# demand-warm of unit B then fight, each load evicting the other, and neither
# finishes. Observed 2026-09-07 as a card that kept emptying itself.
#
# With several units, eviction belongs to the PLANNER — it knows the footprints,
# the demand and the whole card, and this process knows only its own units. So a
# multi-unit node coloads by default and lets YakGrid decide what goes. An
# explicit false is a local safety invariant for a node whose units cannot fit
# together: even if the broker's residence snapshot briefly lags, the manager
# evicts this process's other unit before loading rather than trusting a stale
# grant and running vLLM into occupied VRAM.
_coload_env = os.environ.get("YAKGRID_LLM_COLOAD")
COLOAD = (len(SPECS) > 1) if _coload_env is None else \
    _coload_env.strip().lower() in {"1", "true", "yes"}
try:
    from livestack_node.facade import resolve_device_id as _rdi
    DEVICE_ID_SELF = _rdi(HOST_ID)
except Exception:
    DEVICE_ID_SELF = ""
VLLM_BASE = f"http://127.0.0.1:{VLLM_PORT}"   # single-unit compatibility alias

# One vLLM subprocess per unit, keyed by unit name. Eviction is process death —
# that is the only thing that returns VRAM to the driver — so a unit's process
# is its residency.
_procs: "dict[str, subprocess.Popen]" = {}
_lock = threading.RLock()

# Set the moment this node is told to stop (SIGTERM/SIGINT, see `__main__`).
# `_load` blocks a request thread for up to YAKGRID_LLM_START_TIMEOUT waiting on
# the engine, and uvicorn's graceful shutdown waits for that thread -- so a stop
# that arrives mid-load (a reboot a minute after boot) ran out systemd's whole
# stop timeout, because the engine ignores SIGTERM while it initialises.
_SHUTDOWN = threading.Event()

# Failed starts per unit: (consecutive failures, retry-not-before, last reason).
# A start that fails is retried on a doubling cooldown (30 s .. 10 min) instead
# of on every request; see `_load`.
_START_FAILURES: "dict[str, tuple]" = {}
_START_BACKOFF_S, _START_BACKOFF_MAX_S = 30.0, 600.0


def _note_start_failure(name: str, why: str) -> None:
    fails = _START_FAILURES.get(name, (0, 0.0, ""))[0] + 1
    wait = min(_START_BACKOFF_MAX_S, _START_BACKOFF_S * 2 ** (fails - 1))
    _START_FAILURES[name] = (fails, time.time() + wait, why)
    print(f"[yakgrid-llm] {name}: start failed ({why}), {fails} in a row; "
          f"next start not before {wait:.0f}s unless the broker grants one", flush=True)


def _broker_did_not_know(res: dict) -> bool:
    """Did a non-granting admit mean "I know no unit like that" (a transient
    gap: this node withholds its registration while a load is in flight), as
    opposed to "I know it and will not place it"? Read from the planner's own
    defer reason, carried in `defer_reason` or the plan summary. No reason at
    all reads as a refusal: when the two cannot be told apart, the broker's
    answer stands."""
    reason = res.get("defer_reason")
    if reason is None:
        m = re.search(r"defer \S+ \((.*)\)", str(res.get("plan") or ""))
        reason = m.group(1) if m else ""
    return reason.startswith("no unit satisfies")


# WHAT EACH ENGINE SAID IT COSTS, and which composition it said it for. Set
# after every successful start from the engine's own startup lines
# (livestack_node/vllm_startup.py); the declared `footprint_gb` is only a
# prior until then. Keyed by unit name.
_COMPOSITION: "dict[str, str]" = {}
_COSTS = UnitCostStore(os.environ.get("YAKGRID_UNIT_COSTS_FILE") or os.path.join(
    os.path.expanduser("~"), ".cache", "livestack", "unit-costs.jsonl"))
# One record per forwarded request (openspec: inference-demand-log). Disabled,
# and saying so, when YAKGRID_DEMAND_LOG_AGE_DAYS is unset.
DEMAND = demand_log_from_env(HOST_ID, log=lambda m: print(m, flush=True))
# What THIS node placed elsewhere (fleet_route.route_row), apart from what it
# served: the demand log's readers count a record as a request served.
ROUTES = demand_log_from_env(f"{HOST_ID}-routes", log=lambda m: print(m, flush=True))
# What each unit has MEASURED itself doing on this host (decode tok/s, first
# token), published per unit as `prefer` evidence (`_fleet_inventory`) so a
# caller asking for speed reaches the hardware that has delivered it. Re-read
# from the demand log at start: evidence a node earned survives its restart.
SPEED = SpeedStats()
PRIMED = _prefix.Primed()
# How long each unit took to load here: what a cold unit costs a caller before
# its first token, published as `llm.load_s` for fleet_rank's finish-time rule.
LOADS = LoadTimes(os.environ.get("YAKGRID_UNIT_LOADS_FILE") or os.path.join(
    os.path.expanduser("~"), ".cache", "livestack", "unit-loads.jsonl"))
if getattr(DEMAND, "enabled", False):
    print(f"[yakgrid-llm] speed evidence: {SPEED.seed(DEMAND.path)} sample(s) "
          f"re-read from {DEMAND.path}", flush=True)


# Fields a measured-cost row gets from fitting, not from the engine's startup
# log; a re-measurement carries them forward (see `_record_measurement`).
_FITTED_KEYS = ("state_pages_per_seq", "prefill_tok_s", "decode_tok_s", "state_fit",
                "state_burst", "block_size_source")


def _tee_engine_output(proc: subprocess.Popen, capture: StartupCapture) -> None:
    """Pass the engine's output through to our own stdout (the journal still
    gets every line) while the capture keeps the few it needs. Runs until the
    engine exits: a pipe nobody drains would block vLLM on its next log line."""
    for line in iter(proc.stdout.readline, ""):
        print(line, end="", flush=True)
        capture.feed(line)


def _record_measurement(name: str, spec: dict, cmd: list, capture: StartupCapture) -> None:
    """Turn the captured startup lines into the unit's measured cost.

    The ENGINE digs its own report (`engines/*.py`, unit-measured-cost shape) —
    vLLM prints one, Strata does not and says `unknown` — and this side only
    keeps what it means for the unit: the reported cost, the composition it was
    measured for, and the persistence. Whatever arrives, the unit gets an
    answer: a MeasuredCost, or `unknown` naming what never came. Never 0, and
    never the declared prior silently."""
    # The engine process this node started: an engine that reads its own cost
    # off the process (Strata: NVML per pid, /proc for RAM) needs it. Passing
    # None here made every such reading `unknown` (node-g 2026-10-18).
    proc = _procs.get(name)
    pid = proc.pid if proc is not None and proc.poll() is None else None
    engine = _engine_for(spec)
    row = dict(engine.measure(spec, capture, pid, cmd) or {})
    engine.check_measurement(spec, row)
    if not row:
        return                          # this engine reports nothing at all
    composition = row.pop("composition", None)
    chash = row.get("composition_hash") or ""
    if chash:
        _COMPOSITION[name] = chash
    unit = _UNITS.get(name)
    if unit is not None:
        # REPORTED, NOT YET THE ADMISSION NUMBER. `unit.footprint` stays the
        # declared prior. On node-a the measured minimum (weights +
        # activation + graphs + KV for one max-length request, ~24.6e9 B) plus
        # the broker's default 2 GB device reserve exceeds the card (25.3e9 B):
        # the reserve exists to cover activation that declared footprints omit,
        # and a measured footprint already contains it. Handing the planner the
        # measurement before that double count is fixed made a reload of this
        # unit unplaceable (2026-09-28). See YAKGRID.md, "Unit composition".
        unit.measured_cost = row
    if row.get("measured") == "unknown":
        print(f"[yakgrid-llm] {name}: engine memory report did NOT parse "
              f"(missing {row.get('unmatched')}); footprint is UNKNOWN, not "
              f"{spec.get('footprint_gb')} GB", flush=True)
        return
    parts = ", ".join(
        f"{k} {row[k] / (1 << 30):.2f}" for k in
        ("weights_nontorch", "peak_activation", "kv_bytes", "cuda_graphs") if k in row)
    if "kv_tokens" in row:
        parts += f" = {row['kv_tokens']} tokens"
    print(f"[yakgrid-llm] {name}: measured {row['footprint'] / (1 << 30):.2f} GiB "
          f"({parts}) for {chash[:19] or 'an unhashed composition'}", flush=True)
    if not chash:
        # Cost rows are keyed by composition hash (base, adapters, KV dtype,
        # context — a vLLM launch). An engine that reports none (Strata) still
        # gives the planner its measurement through `unit.measured_cost`; there
        # is just no composition row to keep it under.
        return
    try:
        # KEEP WHAT WAS FITTED. A restart re-measures the startup numbers, but
        # state pages and service rates come from traffic and bursts
        # (`replay_validate --fit-state`, scripts/measure_kv_pages.py) and are
        # not in the startup log. Replacing the row wiped them on every
        # restart (found 2026-10-01: the composer silently fell back to the
        # blended rate).
        prior = _COSTS.load().get(chash) or {}
        kept = {k: prior[k] for k in _FITTED_KEYS if k in prior}
        _COSTS.put({**row, **kept, "unit": name, "host_id": HOST_ID,
                    **({"composition": composition} if composition else {})})
    except Exception as exc:              # persistence is for proposals, never for serving
        print(f"[yakgrid-llm] {name}: could not persist measured cost: {exc}", flush=True)


def _device_total_bytes() -> float:
    """Total VRAM of the card this node speaks for, or 0 when unknowable.
    (Engine-side fact; see engines/vllm.py.)"""
    return _vllm_engine.device_total_bytes()


def _base_of(name: str) -> str:
    return f"http://127.0.0.1:{SPECS[name]['port']}"


def _vllm_up(timeout: float = 2.0, name: str = "") -> bool:
    """Is this unit's engine actually answering on its port? Engine-owned
    (`ready`); the name stays because a dozen call sites and their tests say so."""
    name = name or next(iter(SPECS))
    return _engine_for(SPECS[name]).ready(SPECS[name], timeout=timeout)


def _foreign_listener(name: str) -> bool:
    """Is this unit's port answered by a vLLM THIS node did not start?

    `_vllm_up` asks the port, not the process, so on a host where two nodes read
    one units file without distinct YAKGRID_LLM_PORT_OFFSETs, each node's
    "is my vLLM up?" is answered by the OTHER node's engine. Measured on
    node-a 2026-09-22: a bulk run of embedding requests reached the
    GPU-1 node, which does not hold `embed_multi`; the GPU-0 node did, on the
    same port 8210. The GPU-1 node ensured `embed_multi` locally -- with
    coload off that STOPPED the resident 27B -- and then reported its "own"
    embedder ready at once, because the port already answered. Titles and the
    typed-decision classifier were down 14:09-14:22, and the two nodes then
    took turns starting and stopping the 27B on its shared port.

    A listener we did not start is someone else's engine. Use it; never evict
    our own residents to "load" what is already being served.
    """
    p = _procs.get(name)
    ours = p is not None and p.poll() is None
    return not ours and _vllm_up(name=name)


def _load(name: str = "", device: "str | None" = None,
          budget: "dict | None" = None):
    """Start this unit's ENGINE and block until it actually serves.

    `device` is the placement the PLANNER chose, arriving through
    livestack's warm path. This node is pinned to one card for metering (a
    wrapper that saw every card would report card 0's pressure for a model on
    card 1 — the trap engines/vllm.py's env note records), so the assignment is
    checked against the card this node speaks for rather than used to move the
    process. A node that is told to load somewhere it does not serve says so,
    instead of quietly loading in the wrong place and letting the planner
    believe its own plan.

    Returning before the server is up would let YakGrid mark the unit resident
    and let a request through to a port that is not listening yet.
    """
    name = name or next(iter(SPECS))
    spec = SPECS[name]
    engine = _engine_for(spec)
    with _lock:
        p = _procs.get(name)
        if p is not None and p.poll() is None and _vllm_up(name=name):
            return p
        # Starting here would bind-fail, yet the readiness poll below would see
        # the other engine answer and report OUR load a success.
        # DO NOT RESPAWN A START THAT JUST FAILED. Each attempt costs ~40 s of a
        # vLLM claiming the card and failing; on 2026-09-30 every request paid
        # it, 346 times. A load the broker explicitly granted (it names a
        # device) has had room made for it, so it skips the cooldown.
        fails, not_before, why = _START_FAILURES.get(name, (0, 0.0, ""))
        if device is None and time.time() < not_before:
            raise RuntimeError(
                f"{name}: start failed {fails}x (last: {why}); not retrying for "
                f"{not_before - time.time():.0f}s")
        if _foreign_listener(name):
            raise RuntimeError(
                f"{name}: port {spec['port']} is already served by a "
                f"{engine.name} this node did not start; refusing to load a second "
                f"copy. Give each node on this host its own YAKGRID_LLM_PORT_OFFSET.")
        engine.check_placement(spec, DEVICE_ID_SELF, device)
        env = engine.env(spec, dict(os.environ))
        cmd = engine.argv(spec, budget)
        started = time.time()
        print(f"[yakgrid-llm] starting {engine.name} for {name}"
              f"{f' (planner chose {device})' if device else ''}: {' '.join(cmd)}", flush=True)
        proc = subprocess.Popen(cmd, env=env, start_new_session=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, bufsize=1)
        _procs[name] = proc
        capture = engine.capture()
        threading.Thread(target=_tee_engine_output, args=(proc, capture),
                         name=f"{engine.name}-out-{name}", daemon=True).start()
        deadline = time.time() + float(os.environ.get("YAKGRID_LLM_START_TIMEOUT", "900"))
        while time.time() < deadline:
            if _SHUTDOWN.is_set():
                # Not a failed start: no cooldown, and SIGKILL the engine now
                # (the unit is going away; a graceful stop of a half-loaded
                # engine only repeats the wait that SIGTERM already lost).
                _procs.pop(name, None)
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    proc.kill()
                proc.wait(timeout=10)
                raise RuntimeError(f"{name}: node is shutting down; load abandoned")
            if proc.poll() is not None:
                # The return code alone is not a diagnosis. rc=2 here was
                # argparse rejecting `--disable-log-requests`, removed in vLLM
                # 0.28 — invisible until the journal was read by hand. Point at
                # the log that has the answer.
                _procs.pop(name, None)
                _note_start_failure(name, f"{engine.name} exited during startup "
                                          f"(rc={proc.returncode})")
                raise RuntimeError(
                    f"{engine.name} exited during startup of {name} "
                    f"(rc={proc.returncode}); see `journalctl -u yakgrid-llm` "
                    f"for its stderr")
            if _vllm_up(name=name):
                try:
                    _record_measurement(name, spec, cmd, capture)
                except Exception as exc:
                    _free(name)
                    _note_start_failure(name, str(exc)[:240])
                    raise
                load_s = time.time() - started
                print(f"[yakgrid-llm] {engine.name} ready: {name} after {load_s:.1f}s",
                      flush=True)
                _START_FAILURES.pop(name, None)
                try:
                    LOADS.observe(name, load_s)
                except OSError as exc:    # evidence, never a reason to fail a load
                    print(f"[yakgrid-llm] {name}: could not record load time: {exc}",
                          flush=True)
                return proc
            time.sleep(2)
        _free(name)
        _note_start_failure(name, "not ready before the deadline")
        raise RuntimeError(f"{engine.name} for {name} did not become ready "
                           f"before the deadline")


def _free(name: str = ""):
    """Stop this unit's engine and WAIT for it to die (engine `stop`). Returning
    while the process is still exiting would report VRAM freed that the driver
    has not reclaimed yet, and the planner would then grant against memory that
    is still held."""
    name = name or next(iter(SPECS))
    with _lock:
        p = _procs.pop(name, None)
        if p is None:
            return
        _engine_for(SPECS[name]).stop(p)
def _health_probe_for(name: str):
    """A per-unit functional probe bound to that unit's port.

    The probe must speak the unit's OWN endpoint: a pooling unit answers a chat
    completion with a 400, so probing one with chat would mark a perfectly
    healthy embedder permanently unhealthy — and, because this is the gate on
    admission, it would never serve a single request.
    """
    def probe(_model) -> bool:
        spec = SPECS[name]
        if _attributes_for(spec).get("class") == "embed":
            endpoint, payload = "/v1/embeddings", {"model": spec["model"], "input": "ok"}
        else:
            endpoint, payload = "/v1/chat/completions", {
                "model": spec["model"], "max_tokens": 1,
                "messages": [{"role": "user", "content": "ok"}]}
        try:
            r = httpx.post(f"{_base_of(name)}{endpoint}", json=payload, timeout=30)
            return r.status_code == 200
        except Exception:
            return False
    return probe


def _health_probe(_model) -> bool:
    """FUNCTIONAL probe, not a liveness ping: the unit is healthy only if it
    can actually complete. A vLLM that is up and answering /health while its
    engine has died would otherwise keep attracting traffic."""
    try:
        r = httpx.post(
            f"{VLLM_BASE}/v1/chat/completions",
            json={"model": MODEL, "max_tokens": 1,
                  "messages": [{"role": "user", "content": "ok"}]},
            timeout=30,
        )
        return r.status_code == 200
    except Exception:
        return False


# ONE client for the loopback hop to vLLM, not one per request.
#
# `httpx.AsyncClient()` builds a connection pool AND an SSL context at
# construction — the latter reads the system CA bundle, which is why an
# exhausted descriptor table surfaces as `ssl.create_default_context()` raising
# EMFILE rather than as a socket error. Measured here 2026-09-22 03:48:29: a
# burst of 71 `/v1/classifier` requests in one second against the default 1024
# soft limit produced `OSError: [Errno 24] Too many open files` and five HTTP
# 500s. Simple Jev loops over questions, so ONE classifier call is several of
# these hops.
#
# A shared client pools the loopback connections instead of opening and
# discarding one set per request. It is never closed on a request path — the
# process outlives every request, and closing it would break every request
# after the first.
# WHO MAY SPEND THIS CARD.
#
# `/v1/classifier` had no credential check of any kind. Measured 2026-09-22:
# 1,697 calls in 24 h from ONE off-fleet host at a public address, every one
# `principal=-`, bursting to 71 requests per second — legitimate traffic (the
# benchday hub classifying pane attention), but the only thing standing between
# that endpoint and anyone else who found it was that nobody had.
#
# Same source and same semantics as `hostd`'s admission auth, deliberately: a
# second spelling of "who is asking" is a second thing to get wrong.
# `principals_from_env` returns None when NOTHING is configured, and None means
# AUTH IS OFF — today's behaviour, byte for byte — while an empty table means a
# source was configured and yielded nothing, which fails CLOSED. Both are said
# out loud at startup, because a security control that quietly disabled itself
# is the failure this guards.
#: Sentinel for "not read yet", distinct from None, which is a real answer
#: meaning NOTHING IS CONFIGURED and therefore auth is off.
_UNSET = object()
_CLASSIFIER_PRINCIPALS = _UNSET


def _classifier_principals():
    """The principal table, read once at startup. `None` = nothing configured
    = auth off; `{}` = a source was configured and yielded nothing, which fails
    closed. `fleet_auth.principals_from_env` owns that distinction and logs the
    cause; this only makes the read EAGER.

    Eager because the alternative was measured 2026-09-22 05:04-05:10: the table
    was installed unreadable by this service's user, the lazy read raised inside
    the request path, and a live caller took 73 HTTP 500s over six minutes. The
    same fault read at startup is one line and costs nothing.
    """
    global _CLASSIFIER_PRINCIPALS
    if _CLASSIFIER_PRINCIPALS is _UNSET:
        _load_classifier_principals()
    return _CLASSIFIER_PRINCIPALS


def _load_classifier_principals():
    """Read the credential source, and say which of the three states we are in."""
    global _CLASSIFIER_PRINCIPALS
    from livestack_node.fleet_auth import principals_from_env
    _CLASSIFIER_PRINCIPALS = table = principals_from_env(
        log=lambda m: print(m, flush=True))
    print(f"[classifier] auth is "
          + ("OFF — no credential source configured; any caller may spend this card"
             if table is None else
             f"ON — {len(table)} principal(s): "
             + ", ".join(sorted(p.name for p in table.values()))
             if table else
             "ON but the principal table is EMPTY — every caller is refused"),
          flush=True)

# RELOAD WITHOUT A RESTART.
#
# The table above is read at startup, so activating a new principal used to
# mean restarting the service -- which kills every in-flight classifier/title
# request and takes the vLLM units down for minutes. `kill -HUP` (or
# `systemctl reload yakgrid-llm`) re-reads the SAME source and swaps it in.
#
# The swap is one reference assignment and every request reads the module
# global once, so a request sees the old table or the new one, never a mix.
# A reload that cannot produce a clean table KEEPS THE OLD ONE and says why:
#   * source unset            -> the environment cannot change under a live
#                                process; nothing to reload
#   * empty table / unreadable / world-readable / malformed
#                             -> `principals_from_env` returns {} (fail closed
#                                is right at startup, wrong here: it would
#                                lock out every live caller on a typo)
#   * any entry rejected      -> a table that quietly lost a principal is the
#                                failure this must not cause
# The outcome is logged unconditionally. Only principal NAMES and the
# fingerprints fleet_auth already logs appear; never a token.
def _reload_classifier_principals() -> str:
    """Re-read the credential source. Returns the logged outcome line; the old
    table stays in force unless this returns a line starting `swapped`."""
    global _CLASSIFIER_PRINCIPALS
    try:
        from livestack_node.fleet_auth import principals_from_env
        notes: list = []
        table = principals_from_env(log=notes.append)
        for n in notes:
            print(n, flush=True)
        old = _CLASSIFIER_PRINCIPALS
        if table is None:
            msg = "KEPT old table: no credential source is configured in the environment"
        elif not table:
            msg = ("KEPT old table: the source yielded NO principals "
                   "(unreadable, missing, group/other-accessible, malformed or all entries rejected)")
        elif any("rejected" in n for n in notes):
            msg = "KEPT old table: one or more entries were rejected, refusing a partial table"
        else:
            _CLASSIFIER_PRINCIPALS = table  # the atomic swap
            was = set() if not old else {p.name for p in old.values()}
            now = {p.name for p in table.values()}
            msg = (f"swapped: {len(table)} principal(s) now active: {', '.join(sorted(now))}; "
                   f"added: {', '.join(sorted(now - was)) or '-'}; "
                   f"removed: {', '.join(sorted(was - now)) or '-'}")
    except Exception as e:  # a signal handler must never raise into the loop
        msg = f"KEPT old table: reload raised {type(e).__name__}: {e}"
    print(f"[classifier] principals reload: {msg}", flush=True)
    return msg


_SHARED_CLIENT = None  # type: ignore[var-annotated]
_SHARED_CLIENT_LOCK = asyncio.Lock()


async def _shared_client() -> httpx.AsyncClient:
    """The process-wide client for loopback calls to the vLLM unit."""
    global _SHARED_CLIENT
    if _SHARED_CLIENT is None:
        async with _SHARED_CLIENT_LOCK:
            if _SHARED_CLIENT is None:
                _SHARED_CLIENT = httpx.AsyncClient(
                    timeout=float(os.environ.get("YAKGRID_LLM_PROXY_TIMEOUT", "300")),
                    # Bounded on purpose. Unbounded pooling against a single
                    # upstream is the same descriptor problem one layer down.
                    limits=httpx.Limits(max_connections=int(
                        os.environ.get("YAKGRID_LLM_MAX_CONNECTIONS", "64")),
                        max_keepalive_connections=16))
    return _SHARED_CLIENT


app = FastAPI(title="yakgrid-llm", version="1.0.0")

# EAGER. The whole point: a credential source that cannot be read is a startup
# line, not a per-request 500 discovered by whoever was calling at the time.
_load_classifier_principals()


def _gpu_call(fn):
    """Run `fn` holding the node's `_lock`. EVERY `manager.ensure` goes through
    here, so the lock order is always `_lock` then the manager's `_guard`.

    The idle sweep and the facade's warm/evict already did; the proxy's ensure
    and warm-on-start did not, and took `_guard` first, then `_lock` inside
    `_load`. node-a 2026-11-01 11:38:54: the sweep held `_lock` waiting
    for `_guard` while a media-corpus request's ensure held `_guard` waiting for
    `_lock`. Every later warm/evict queued behind them until the 40 AnyIO
    worker threads were all parked, and from 11:51:48 `/health` and
    `/livestack/*` stopped answering (chat, async, still routed to the fleet).
    """
    with _lock:
        return fn()


from livestack_node import ManagedUnit, ResidencyPolicy, attach, counting  # noqa: E402
from livestack_node.client import admit  # noqa: E402
from livestack_node.transport import Cancel as _Cancel  # noqa: E402


class _QueuedUnit(ManagedUnit):
    @property
    def busy(self) -> bool:
        # A slot, not the whole facade's proxy load or a waiting ticket, owns
        # the engine until release. Sample under the queue's own lock. No
        # separate flag to go stale on a disconnect or concurrent completion.
        return _QUEUES.status(self.name, _max_concurrent(self.name))["in_flight"] > 0


_UNITS = {
    name: _QueuedUnit(
        name,
        # `device` is accepted, so livestack passes the planner's placement in
        # (ManagedUnit introspects the loader). A loader without it is called
        # as before, which is why every other node in the fleet is unaffected.
        loader=(lambda n=name: (lambda device=None, budget=None: _load(n, device, budget)))(),
        freer=(lambda n=name: (lambda: _free(n)))(),
        # A unit that pins host RAM declares `ram_gb` and gets a VECTOR
        # footprint: the card number and the host-RAM claim, planned by two
        # pools (planner HOST_DIMS). A unit without one stays the int it was.
        footprint=({**({"ram_bytes": spec["ram_gb"] * (1 << 30)}
                       if spec.get("ram_gb") else {}),
                    "vram_bytes": int(spec["footprint_gb"] * (1 << 30))}
                   if spec.get("ram_gb") else int(spec["footprint_gb"] * (1 << 30))),
        # WHOLE-DEVICE claim, and WHICH ENGINE runs it (rev pinned, for the
        # ledger record). Neither is requestable: how a unit runs is not what
        # it is (yakgrid-engine-units design §4, §6).
        exclusive_device=bool(spec.get("exclusive_device", False)),
        engine=str(spec.get("engine") or "vllm"),
        engine_rev=_engine_for(spec).rev(spec),
        # SOFT_PIN. Measured 2026-09-05: an evicted unit takes ~50.7 s to answer
        # its first request, against the hub's 35 s title timeout and 15 s
        # attention timeout — a cold start is a missed title every time. Not
        # HARD_PIN: HARD_PIN means "never preempted", and the point of routing
        # the LLM through YakGrid is that it CAN shed the LLM under real
        # pressure — SOFT_PIN still evicts then, HARD_PIN refuses to.
        # PER-UNIT, falling back to the node default. One node now serves models
        # with different claims on the card: the hub's title model must stay warm
        # (a cold start costs a title), while an eval model used a few times a
        # day must not. With one policy for the whole node, the judge's SOFT_PIN
        # restore kept re-claiming a card that cannot hold both, evicting titles
        # each time round.
        residency_policy=getattr(
            ResidencyPolicy,
            str(spec.get("residency")
                or os.environ.get("YAKGRID_LLM_RESIDENCY", "SOFT_PIN")).upper()),
        health_check=_health_probe_for(name),
        spread_group=SPREAD_GROUP,
        attributes=spec.get("attributes") or {},
        # Declared economics (see `_unit_specs`): carried to the coordinator's
        # /residence report and from there into the planner's Unit. None =
        # undeclared, and the node's report omits the field so the broker
        # keeps its defaults.
        min_residency_s=spec.get("min_residency_s"),
        reload_cost=spec.get("reload_cost"),
        priority=spec.get("priority"),
    )
    for name, spec in SPECS.items()
}
def _stopped(name: str) -> bool:
    """No engine process for this unit: none this node started, and nothing
    accepting connections on its port (an engine adopted across a restart is
    not ours but is up). A FACT, unlike the health probe behind `resident`
    (a busy engine can miss one): the broker believes it at once instead of
    keeping the unit resident for its grace period (hostbroker
    `authoritative_absent`). Without it, after this node's own idle sweep the
    broker granted flash_next as "resident" on a card an image worker had
    since filled, and the start died at cublasCreate (xc-tower-ubuntu 2026-12-02)."""
    import socket
    p = _procs.get(name)
    if p is not None and p.poll() is None:
        return False
    try:
        with socket.create_connection(("127.0.0.1", int(SPECS[name]["port"])), timeout=0.5):
            return False
    except OSError:
        return True


def _host_held(name: str) -> int:
    """Host RAM the engine this node started holds now. While the unit loads, the broker
    charges its `ram_bytes` less this (`hostbroker._host_pools`)."""
    from livestack_node.process_node import worker_host_memory
    p = _procs.get(name)
    return worker_host_memory(p.pid)["resident"] if p is not None and p.poll() is None else 0


# Units another host holds warm, by the fleet view, read off the request path: the residence
# report must not wait for the fleet broker, which itself reads residence reports.
_WARM_ELSEWHERE: "frozenset[str]" = frozenset()
WARM_ELSEWHERE_EVERY_S = 10.0


def _watch_warm_elsewhere():
    global _WARM_ELSEWHERE
    while True:
        try:
            _WARM_ELSEWHERE = _warm_elsewhere_in(_fleet_view(FLEET_URL), SELF_BASE)
        except Exception as e:
            _WARM_ELSEWHERE = frozenset()       # unknown is not "yes"
            print(f"[yakgrid-llm] fleet view unreadable: {type(e).__name__}: {e}", flush=True)
        time.sleep(WARM_ELSEWHERE_EVERY_S)


for _name, _u in _UNITS.items():
    _u.extra_report = (lambda n=_name: {"stopped": _stopped(n),
                                        "host_held_bytes": _host_held(n),
                                        "served_count": _SERVED.get(n, 0),
                                        # A waiting admission may ask it to step aside
                                        # (planner `Yield`): its callers have a warm copy.
                                        "can_yield": n in _WARM_ELSEWHERE,
                                        # So that another host does not count on this copy.
                                        "fenced": _fenced(n),
                                        "demand_log": DEMAND.status(),
                                        # Per-unit queue depth (design §4a):
                                        # what is in flight and what is waiting,
                                        # so a saturated unit is visible before
                                        # it is a pile-up.
                                        "queue": _QUEUES.status(n, _max_concurrent(n))})


def _readiness() -> dict:
    """What this node can serve ITSELF, not what answers on its ports.

    `_vllm_up` asks the PORT. On a host where two nodes read one units file
    without distinct `YAKGRID_LLM_PORT_OFFSET`s, the other node's engine answers
    — so this node reported `ready: true` and `serving llm_title, embed_multi`
    for units it never started and does not hold.

    Measured on node-a 2026-09-23: `node-a-gpu0` ran no vLLM
    at all, yet advertised `kinds: ['llm']`, `ready: true` and both units. It
    sorts before `-gpu1`, so it won every `kind=llm` lookup and forwarded each
    request into gpu1's engine through this node's serialising proxy: 0.9 s at
    concurrency 1, p50 7.5 s at 25, and ~86% of the hub's classifier calls
    aborted on an 8 s deadline. `_foreign_listener` already told this module the
    difference; readiness simply did not ask it.

    A listener we did not start is someone else's engine. Saying so is the
    difference between a node that is cold — which the fleet handles, and which
    loads on demand — and a node that claims to be warm and is a proxy.
    """
    live = [n for n in SPECS if _vllm_up(name=n) and not _foreign_listener(n)]
    foreign = [n for n in SPECS if _foreign_listener(n)]
    if live:
        detail = "serving " + ", ".join(live)
    elif foreign:
        # NAMED, not silent. This is a misconfiguration an operator can fix in
        # one line, and the node is the only thing positioned to notice it.
        detail = ("no unit resident; " + ", ".join(foreign)
                  + " on this host are served by a vLLM this node did not start "
                    "— give each node its own YAKGRID_LLM_PORT_OFFSET")
    else:
        detail = "no unit resident"
    return {
        "ready": bool(live),
        "load": {"requests_open": _requests_open()},
        "detail": detail,
        "model": ", ".join(SPECS[n]["model"] for n in live) or MODEL,
    }


# This node PROXIES; it never takes a livestack lease per request, so the
# lease-derived in_flight the facade would otherwise infer reads 0 no matter how
# many generations are in flight. Count our own, and let the facade label it
# `in_flight_source: "server"` so a consumer can tell that 0 means idle.
_busy = counting()
# Engine occupancy omits clients uploading the body or waiting on the broker.
# Track them for node drains independently of placement and slot ownership.
_requests_open = counting()
# Uvicorn's keep-alive timer only applies between requests. A vanished
# uploader can otherwise hold a node drain indefinitely without a slot.
_BODY_IDLE_TIMEOUT_S = 120.0


class _CountRequests:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope.get("path", "").startswith("/v1/"):
            return await self.app(scope, receive, send)

        pending = True

        async def read():
            nonlocal pending
            # Once the upload ends, streaming responses may still listen for
            # disconnects. Never impose an upload deadline on generation.
            if not pending:
                return await receive()
            try:
                message = await asyncio.wait_for(receive(), timeout=_BODY_IDLE_TIMEOUT_S)
            except asyncio.TimeoutError as exc:
                raise HTTPException(status_code=408, detail="Timed out receiving request body",
                                    headers={"Connection": "close"}) from exc
            pending = message.get("more_body", False)
            return message

        # ASGI includes the final response body and preserves disconnects.
        # A classifier and its internal chat can both be open. Only zero
        # means the facade has no outstanding HTTP work.
        with _requests_open:
            return await self.app(scope, read, send)


app.add_middleware(_CountRequests)

# Per-unit admission queues (design §4a): at most `max_concurrent` in flight,
# bounded FIFO of 64 waiting, 429 with the queue state beyond that.
_QUEUES = _Queues(reserves={n: s.get("short_slots", 0) for n, s in SPECS.items()})
_SERVICE_HISTORY = ServiceHistory()
_SLOT_RECEIPT = "x-yakgrid-slot-receipt"


from concurrent.futures import ThreadPoolExecutor as _TPE  # noqa: E402
_ENSURE_POOL = _TPE(max_workers=int(os.environ.get("YAKGRID_LLM_ENSURE_THREADS", "16")),
                    thread_name_prefix="ensure")


def _ensure_while_counted(ensure):
    """Reserve the facade before a unit starts loading for this request.

    Once a newly loaded unit reports resident, queued admission can immediately
    evict it. Counting only when the upstream request is sent leaves a gap
    between `manager.ensure()` making the unit visible and the handler reaching
    `client.send()`. On success, ownership passes through send to the response
    body iterator.
    """
    _busy.acquire()
    try:
        return ensure()
    except BaseException:
        _busy.release()
        raise


async def _nothing_held(_):
    # A nonexclusive admission has no lease or other handle to return.
    pass


async def _admit_while_connected(request, *args, **kwargs):
    """Cancel the broker socket too. Canceling a run_in_executor future
    alone leaves hostd waiting for a connection that is still open."""
    if getattr(request, "is_disconnected", None) is None:
        return await _off_loop(lambda: admit(*args, **kwargs))
    if await _caller_gone(request):
        raise _CallerGone()
    cut = _Cancel()
    try:
        answer = await _while_connected(
            request, _off_loop(lambda: admit(*args, **kwargs, cancel=cut)), _nothing_held)
    except BaseException:
        cut.cancel()
        raise
    # A fast reply (or one racing the disconnect) can win without a
    # single poll. Never turn a known disconnect into a fresh engine load.
    if await _caller_gone(request):
        raise _CallerGone()
    return answer


async def _await_room(unit: str, body, why: str, request=None) -> None:
    """Re-admit `unit` (the broker may evict an idle tenant for it) and start it,
    until it starts or the caller's wait budget runs out; then raise NoRoom."""
    try:
        budget = min(_wait_budget(body if isinstance(body, dict) else None),
                     max(0.0, ADMIT_TIMEOUT - 30.0))
    except ValueError:
        budget = 0.0
    deadline = time.time() + budget
    print(f"[yakgrid-llm] {unit}: {why}; asking for room again for up to {budget:.0f}s", flush=True)
    while True:
        remaining = deadline - time.time()
        if remaining <= 0:
            raise _NoRoom(why)
        seen = dict(manager.evictions)
        res = await _admit_while_connected(
            request, unit, owner_id=f"yakgrid-llm:{HOST_ID}", token=_FLEET_TOKEN,
            timeout=ADMIT_TIMEOUT, queue_wait_s=remaining)
        if res.get("granted"):
            try:
                await asyncio.get_running_loop().run_in_executor(
                    _ENSURE_POOL, lambda: _ensure_on_gpu(unit, seen))
                return
            except _NoRoom as e:
                why = str(e)
        pause = min(NO_ROOM_POLL_S, max(0.0, deadline - time.time()))
        await _while_connected(request, asyncio.sleep(pause), _nothing_held)


def _ensure_on_gpu(unit: str, evictions_seen: "dict | None" = None, *, warm_stamp=None):
    """The proxy's ensure: counted (`_ensure_while_counted`) and under
    `_gpu_call`, which fixes the lock order (see `_gpu_call`).

    `evictions_seen` is `manager.evictions` as it was before this request was
    admitted (or took the resident shortcut, which skips admission). If `unit`
    has been evicted since and is not resident, that admission no longer holds:
    loading it now would start an engine the broker never placed, on a card it
    may have just drained for an exclusive lease (zz-whitby 2026-12-19 20:58: a
    request queued behind a busy qwen4_35b restarted it 0 s after the lease
    drain evicted it, and the leaseholder ran out of memory). Raise NoRoom
    instead, so the caller asks the broker again. Checked under `_gpu_call`,
    which evictions also run under, so no eviction can land between the check
    and the load."""
    def ensure():
        if warm_stamp is not None and not _same_resident(unit, warm_stamp):
            raise _NoRoom(f"{unit} lost its warm resident before handoff")
        if (evictions_seen is not None and unit not in manager.resident
                and manager.evictions.get(unit, 0) != evictions_seen.get(unit, 0)):
            raise _NoRoom(f"{unit} was evicted after this request was admitted")
        return manager.ensure(unit)
    return _ensure_while_counted(lambda: _gpu_call(ensure))


_SERVED: "dict[str, int]" = {}


def _release_slot(ctx: dict) -> None:
    """Give this request's queue place back (design §4a).

    Idempotent on purpose: the response paths release at three different points
    (stream end, upstream error, refusal replay) and an exception may beat any
    of them to it. A request that dies must not hold a queue place forever."""
    slot = ctx.pop("queue_slot", None)
    name = ctx.get("unit")
    if slot is not None:
        slot.release()
        # A request this unit took is done: the broker reads the rise in
        # `served_count` as "it has served since it loaded" (hostbroker
        # `_stamp_lifecycle`), which ends its unserved protection.
        if name:
            _SERVED[name] = _SERVED.get(name, 0) + 1

def _service_estimate(name, body):
    """Approximate time occupying one batch slot, using measured decode speed.

    max_tokens is a conservative output bound, not a promise about actual length.
    First-token timing includes the measured prompt/prefill overhead.
    """
    stats = SPEED.summary(name)
    tokens = (body or {}).get("max_completion_tokens", (body or {}).get("max_tokens"))
    decode = (stats.get("decode_recent_tok_s") or stats.get("decode_tok_s_burst")
              or stats.get("decode_tok_s"))
    if (isinstance(tokens, int) and not isinstance(tokens, bool) and tokens > 0
            and isinstance(decode, (int, float)) and decode > 0):
        return tokens / decode + (stats.get("first_token_ms") or 0) / 1000
    return None


async def _discard_slot(slot):
    slot.release()


def _fenced(name: str) -> bool:
    try:
        return _drains.serving_fence(SELF_BASE + "/livestack", name) is not None
    except _drains.DrainSnapshotError:
        return True         # `_check_drain` refuses its callers until the ledger is readable


def _stepping_aside(name: str) -> bool:
    """Fenced by a drain while another host holds it warm: its callers belong there, so
    this node does not offer it. With no warm copy elsewhere a fenced unit is still
    offered, and `_check_drain` tells the caller when to ask again."""
    return name in _WARM_ELSEWHERE and _fenced(name)


def _check_drain(ctx, name):
    try:
        fence = _drains.serving_fence(SELF_BASE + "/livestack", name)
    except _drains.DrainSnapshotError as exc:
        ctx["drain_error"] = "drain_snapshot_unavailable"
        raise HTTPException(status_code=503, detail={"error": ctx["drain_error"],
                                                     "reason": str(exc)}) from exc
    if fence is not None:
        ctx["drain_id"] = fence["drain_id"]
        raise HTTPException(status_code=429, detail=fence,
                            headers={"Retry-After": str(fence["retry_after_s"])})


def _check_host_wait(reply, *, positive_wait: bool, expired: bool):
    """Only the broker's ungranted FIFO expiry proves no engine work began."""
    if "queue_error" not in reply:
        return
    # A contradictory denial (including a purported grant) cannot authorize
    # either loading a unit or accounting the call as a queue refusal.
    if (positive_wait and expired and reply.get("queue_error") == "queue_deadline_exceeded"
            and set(reply) == {"granted", "device_id", "plan", "queue_error", "reason",
                              "defer_reason", "request_id"}
            and reply["granted"] is False and reply["device_id"] is None
            and reply["plan"] == {} and reply["defer_reason"] is None
            and isinstance(reply["request_id"], str) and reply["request_id"].strip()
            and isinstance(reply["reason"], str) and reply["reason"].strip()):
        # Use the same minimum backoff as an exhausted resident queue.
        # The host does not know when competing work will finish.
        raise HTTPException(status_code=429, detail={"error": "queue_deadline_exceeded"},
                            headers={"Retry-After": "1"})
    raise HTTPException(status_code=503, detail="unconfirmed host queue refusal")


def _retry_after(detail) -> dict:
    """When a refused caller's own wait budget would fit the queue, clamped 1..300 s.
    A 429 without it was retried every 0.15 s for hours (public-tokyo, 2026-12-22)."""
    wait = float(detail["estimated_wait_s"]) - float(detail["max_wait_s"])
    return {"Retry-After": str(int(max(1, min(300, math.ceil(wait)))))}


async def _queue_admit(name, body, ctx, request=None):
    try:
        budget, urgency = _wait_budget(body), _urgency_of(body)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    ctx["unit"] = name
    _check_drain(ctx, name)
    receipt = ctx["queue_receipt"] = _QueueReceipt(ctx.get("t0_mono"))
    try:
        broker_ms = ctx.get("broker_wait_ms", 0.0)
        if isinstance(body, dict) and "yakgrid_max_wait_s" in body:
            budget = max(0.0, budget - broker_ms / 1000)
        queued_at = time.monotonic()
        price = _SERVICE_HISTORY.quote(
            name, body if ctx.get("path") == "chat/completions" else None,
            _service_estimate(name, body), classifier=ctx.get("route") == "classifier")
        short = ctx.get("path") == "chat/completions" and _bounded_text(body)
        if (price.get("classifier") and ctx.get("routed_by") and request is not None
                and _SERVICE_HISTORY.pending_question(request.headers.get(_SLOT_RECEIPT))):
            price["single_question"] = True
        ctx["service_price"] = price
        ctx["bounded_text"] = short
        acquisition = _QUEUES.acquire_async(name, _max_concurrent(name), max_wait_s=budget,
                                            service_s=price["seconds"], urgency=urgency,
                                            short=short, evidence=price, receipt=receipt)
        slot = await _while_connected(request, acquisition, _discard_slot)
    except _CallerGone as e:
        ctx["unit"] = name
        ctx["queue_ms"] = broker_ms + (time.monotonic() - queued_at) * 1000
        raise HTTPException(status_code=499, detail="the caller went away while queued") from e
    except _QueueFull as e:
        raise HTTPException(status_code=429, detail=e.detail, headers=_retry_after(e.detail))
    ctx["queue_slot"], ctx["queue_ms"] = slot, slot.queue_ms + broker_ms
    ctx["in_flight"] = _QUEUES.status(name, _max_concurrent(name))["in_flight"]
    return slot


def _hardware() -> dict:
    """What this node runs on, for an explanation — never a ranking input. The
    ranking reads measured speed; hardware says WHY one host measured faster
    (a 3D V-Cache CPU and DDR5 feed a host-RAM-resident MoE faster)."""
    out: dict = {}
    try:
        with open("/proc/cpuinfo", "r", encoding="utf-8") as fh:
            out["cpu"] = next((ln.split(":", 1)[1].strip() for ln in fh
                               if ln.startswith("model name")), None)
        out["cpu_threads"] = os.cpu_count()
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            kb = next(int(ln.split()[1]) for ln in fh if ln.startswith("MemTotal:"))
        out["ram_gib"] = round(kb / (1 << 20), 1)
    except Exception:
        pass
    try:
        gpu = subprocess.run(
            ["nvidia-smi", f"--id={os.environ.get('CUDA_VISIBLE_DEVICES', '0').split(',')[0]}",
             "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5).stdout.strip().split(", ")
        if len(gpu) == 3:
            out.update(gpu=gpu[0], gpu_mib=int(float(gpu[1])), driver=gpu[2])
    except Exception:
        pass
    return out


_HARDWARE = _hardware()


def _fleet_inventory() -> dict:
    """What the fleet ranks this node on: each unit's own `prefer` inventory
    (`fleet_rank._unit_evidence` reads the serving unit's, not a node average)
    and the hardware it was measured on."""
    return {"units": {n: _inventory_for(n) for n in SPECS}, "host": _HARDWARE}


def _launch_recipe() -> dict:
    """How this node runs its units, for the unit catalog (livestack catalog_node.py writes a
    host's unit file from it): the unit rows exactly as declared, the interpreter and the
    directory. Rows hold no credentials (tokens live in the environment, not here)."""
    return {"kind": "yakgrid-llm", "argv": [_sys.executable, os.path.abspath(_sys.argv[0])],
            "cwd": os.getcwd(), "units": json.loads(_UNITS_ENV) if _UNITS_ENV else []}


manager, residence = attach(
    app, host_id=HOST_ID, kind=NODE_KIND, units=_UNITS,
    idle_seconds=IDLE_EVICT_SECONDS, coload=COLOAD,
    gpu_call=_gpu_call, port=NODE_PORT, readiness=_readiness,
    in_flight=_busy, inventory=_fleet_inventory, launch=_launch_recipe,
)


def _view_with_self(view):
    """The fleet view with THIS node's row as it is now: which units are resident
    and each unit's live queue, from this process rather than the broker's last
    snapshot of it. The node is the authority on itself, and the snapshot lags:
    2026-11-25, right after a restart node-g's row still said nothing was
    resident while its 2 slots were full with 4 waiting, so every target was
    "cold, the only llm", no finish time could be compared, and the overflow went
    by distance to an 18 s load on the tower over a 4 s one on node-h."""
    if not isinstance(view, dict) or not isinstance(view.get("hosts"), dict):
        return view
    resident = {n for n in getattr(manager, "resident", ()) if n in SPECS and _vllm_up(name=n)
                and not _stepping_aside(n)}
    hosts = {}
    for hid, host in view["hosts"].items():
        nodes = []
        for n in (host or {}).get("nodes") or []:
            peer = str(n.get("peer") or "")
            if peer.endswith("/livestack") and peer[: -len("/livestack")].rstrip("/") == SELF_BASE.rstrip("/"):
                n = {**n, "ready": bool(resident),
                     "detail": "resident" if resident else "no unit resident",
                     "inventory": _fleet_inventory(),
                     "units": [{**u, "resident": u.get("kind") in resident} if isinstance(u, dict) else u
                               for u in n.get("units") or []]}
            nodes.append(n)
        hosts[hid] = {**host, "nodes": nodes}
    return {**view, "hosts": hosts}


@app.post("/yakgrid/route")
async def route_explain(request: Request):
    """DRY RUN: where would this chat request be served, and why — computed by
    the same functions the proxy uses, loading and forwarding nothing.

    Body: the chat-completions body you would send (`yakgrid_requires`,
    `yakgrid_prefer`, `model`, `tools`, ...). Answer: the requirement as
    resolved, this node's units in preference order with their receipts and
    measured speed, and — for a speed preference — the fleet ranking with each
    candidate's reason. `x-yakgrid-routed` on the request is honoured exactly as
    the proxy honours it."""
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="yakgrid: body must be JSON")
    requirement = _requirement_from(body)
    try:
        prefer = _prefer_from(body)
        budget = _wait_budget(body)
        urgency = _urgency_of(body)
    except (_PreferenceError, ValueError) as e:
        raise HTTPException(status_code=400, detail=f"yakgrid: {e}")
    derived = _derived_requirements("chat/completions", body)
    if requirement is not None and derived:
        requirement = _and_derived(requirement, derived)
    short = _bounded_text(body)
    local = []
    for n in _ordered(prefer):
        _k, receipt = _prefer_key(n, prefer)
        offer = _queue_offer(_QUEUES.status(n, _max_concurrent(n)), urgency, short)
        price = _SERVICE_HISTORY.quote(
            n, body, _service_estimate(n, body),
            classifier=request.headers.get("x-yakgrid-origin") == "classifier")
        local.append({"unit": n,
                      "satisfies": requirement is None or _local_satisfies(n, requirement),
                      "resident": n in getattr(manager, "resident", ()),
                      "speed": SPEED.summary(n), "preferences": receipt,
                      "queue_offer": {**offer, "bounded_text": short,
                                      "request_service_s": price["seconds"], "service_price": price,
                                      "caller_max_wait_s": budget,
                                      "within_wait_budget": offer["estimated_wait_s"] <= budget}})
    out = {"node": SELF_BASE, "host": HOST_ID, "hardware": _HARDWARE,
           "requirement": requirement, "prefer": prefer, "local": local}
    regions, regions_source = _request_regions(request, body)
    trigger = None
    if FLEET_URL:
        named = _model_choice(body) if requirement is None else None
        unit = named or _default_unit()
        trigger = _wants_fleet_route(
            prefer, request.headers,
            no_warm_local=(named is None
                           and not _local_ready(requirement, prefer, unit, regions, urgency, short)),
            saturated=named is None and _local_saturated(requirement, prefer, unit, regions, urgency, short),
            slow=named is None and _local_slow(requirement, prefer, unit, regions, _expected_tokens(body)))
    if trigger:
        view = _as_seen_by(_view_with_self(_fleet_view(FLEET_URL)), urgency, short)
        if view is None:
            out["fleet"] = {"decision": "no fleet view", "fleet": FLEET_URL}
        else:
            rec = _fleet_choose(view, requirement, prefer, SELF_BASE,
                                expected_tokens=_expected_tokens(body), regions=regions,
                                bounded_generation=short and body["max_tokens"] == 200)[1]
            age = _view_age_s(FLEET_URL)
            rec.update(trigger=trigger, regions_source=regions_source, view_age_s=age,
                       view_stale=bool(age is not None and age > 10.0))
            out["fleet"] = rec
    else:
        out["fleet"] = {"decision": "not routed",
                        "why": ("no fleet broker configured" if not FLEET_URL else
                                "already routed" if request.headers.get(_ROUTED_HEADER) else
                                "a resident, unsaturated, in-policy unit here serves it, and "
                                "no speed preference asks for more")}
    return JSONResponse(out)


# A unit whose vLLM died is NOT resident, whatever this process last believed.
#
# The subprocess can go without us: OOM-killed, killed by an operator, crashed
# after startup. The ManagedUnit still holds its model handle, so the node keeps
# reporting the unit resident and the PLANNER keeps reserving its footprint —
# budgeting for a model that does not exist. Observed 2026-09-07: a card that was
# physically empty was reported as 12.88 GB in use, and every placement onto it
# was refused for want of room that was actually free.
#
# So: reconcile against the processes we started, and tell the manager to drop
# what is gone. Cheap (a poll of Popen.poll()), and it runs regardless of whether
# anything is asking, because the wrong answer is what a planner reads.
def _reap(name: str):
    """Drop a unit whose engine is gone. Under `_gpu_call`, so the lock order is the one
    every path keeps: node `_lock`, then the manager's `_guard`. The reaper used to call
    `manager.request_evict` bare (guard, then `_lock` inside `_free`), the reverse of every
    `_gpu_call`: xc-tower-ubuntu 2026-12-04, the reaper held the guard waiting for `_lock`
    while an ensure held `_lock` waiting for the guard, and the node stopped answering
    (`/livestack/capability` timing out) with its in-flight counts frozen for over an hour."""
    return _gpu_call(lambda: manager.request_evict(name))


def _reap_dead_units():
    while True:
        time.sleep(float(os.environ.get("YAKGRID_LLM_REAP_SECONDS", "20")))
        try:
            for name in list(getattr(manager, "resident", ()) or ()):
                proc = _procs.get(name)
                if proc is not None and proc.poll() is None:
                    continue                      # alive
                if _vllm_up(name=name):
                    continue                      # someone else's, still serving
                print(f"[yakgrid-llm] {name} is marked resident but its vLLM is gone "
                      f"— dropping it so the planner stops reserving its footprint",
                      flush=True)
                _procs.pop(name, None)
                try:
                    _reap(name)
                except Exception as e:            # never let the reaper die
                    # Print the TYPE too. This handler swallowed a NameError
                    # (`gpu_call` for `_gpu_call`) once every 20s for hours: the
                    # phantom residency was never dropped, the planner kept
                    # reserving 21 GB for a dead vLLM, and every request 503'd
                    # with the node reporting itself healthy. A reaper that
                    # cannot die must still say loudly what stopped it.
                    print(f"[yakgrid-llm] reap of {name} failed: "
                          f"{type(e).__name__}: {e}", flush=True)
        except Exception as e:
            print(f"[yakgrid-llm] reaper error: {e}", flush=True)


threading.Thread(target=_reap_dead_units, daemon=True).start()


if WARM_ON_START:
    def _warm_on_start():
        # Give the facade a moment to bind before the first ensure, so the
        # load does not race attach's own startup bookkeeping.
        time.sleep(2)
        # Let the peer list populate before asking who holds what: every node
        # announces itself on startup, and a check against an empty list sees no
        # holder and loads.
        time.sleep(float(os.environ.get("YAKGRID_LLM_WARM_SETTLE", "10")))
        # What is hot after a reboot is an OPERATOR decision and must not share
        # a mechanism with request routing. `next(iter(SPECS))` warmed whichever
        # unit was declared first, so reordering the config silently changed
        # what a cold node comes back holding. Units opt in with
        # `"warm_on_start": true`; absent any, the declared default; absent
        # both, nothing is warmed and the reason is printed rather than guessed.
        names = [n for n in sorted(SPECS, key=_selection_rank)
                 if SPECS[n].get("warm_on_start")]
        if not names:
            names = [n for n in sorted(SPECS, key=_selection_rank)
                     if SPECS[n].get("default")]
        if not names:
            print("[yakgrid-llm] warm-on-start: no unit declares warm_on_start "
                  "or default — warming nothing", flush=True)
            return
        if len(names) > 1:
            # This process owns ONE card. Warming two units that cannot coload
            # is the eviction fight described at COLOAD, so say so out loud
            # instead of letting them take turns unloading each other.
            print(f"[yakgrid-llm] warm-on-start: {len(names)} units flagged "
                  f"({', '.join(names)}) — they must fit this card together",
                  flush=True)
        # `warm_on_start` is a claim about the HOST, not about this process:
        # "this unit should be hot somewhere". Two nodes reading one units file
        # — the normal shape for a two-card box — each read it as "hot HERE" and
        # every flagged unit was loaded once per card. Measured on a 2x3090 box:
        # two 21.7 GB copies of the same 27B, both cards full, and no room left
        # for the small embedding unit the planner was then asked to place. It
        # then granted a device no LLM node speaks for, because the same card
        # carries one device id per tenant.
        #
        # A peer that already holds it IS the copy. This is the same question
        # the serving path asks before forwarding (`_peer_at`); warm-on-start
        # simply never asked it, and so decided placement locally — the one
        # thing this file says over and over that admission exists to take away
        # from a node.
        # `warm_on_start` is a claim about the HOST — "this unit should be hot,
        # once". A peer of our kind that already holds it IS that copy, so warm
        # nothing and let requests forward there (the serving path does this for
        # itself; see `_held_elsewhere` at the proxy).
        #
        # Deliberately NOT routed through `admit`: warming is an operator
        # decision about what a cold node comes back holding, and a planner that
        # refuses — as it does while its bookkeeping still reserves a card for a
        # vLLM that has since died — would leave the node holding nothing at all.
        # Placement arbitration belongs on the REQUEST path, where a refusal can
        # be reported to a caller instead of silently yielding an empty node.
        for n in names:
            held = _held_elsewhere(n)
            if held:
                print(f"[yakgrid-llm] warm-on-start: {n} already held by {held} "
                      f"— not loading a second copy", flush=True)
                continue
            if _foreign_listener(n):
                print(f"[yakgrid-llm] warm-on-start: {n}'s port {SPECS[n]['port']} is already "
                      f"served by a vLLM this node did not start — not loading. Two nodes "
                      f"share this port: give each its own YAKGRID_LLM_PORT_OFFSET.", flush=True)
                continue
            try:
                _gpu_call(lambda n=n: manager.ensure(n))
                print(f"[yakgrid-llm] warm-on-start: {n} resident", flush=True)
            except Exception as e:
                print(f"[yakgrid-llm] warm-on-start failed for {n}: {e}", flush=True)

    threading.Thread(target=_warm_on_start, daemon=True).start()


BROKER_URLS = [u.strip() for u in
               os.environ.get("LIVESTACK_BROKER_URL", "").split(",") if u.strip()]
# The FLEET broker, for routing a speed preference across hosts (fleet_route).
# `LIVESTACK_BROKER_URL` lists the host broker first and the fleet broker after
# it, so the last of two entries is the fleet one; a node announcing to its
# host broker alone has no fleet to route over and keeps local behaviour.
FLEET_URL = (os.environ.get("YAKGRID_LLM_FLEET_URL", "").strip()
             or (BROKER_URLS[-1] if len(BROKER_URLS) > 1 else ""))
# How the fleet names THIS node: the announced address (LIVESTACK_NODE_HOST).
SELF_BASE = (f"http://{os.environ.get('LIVESTACK_NODE_HOST', '127.0.0.1').strip()}"
             f":{NODE_PORT}")
if FLEET_URL:
    threading.Thread(target=_watch_warm_elsewhere, name="warm-elsewhere", daemon=True).start()
# A single-unit node on a single-card box has nothing to arbitrate; going
# through admission there would only add a round trip. Set this when a node
# shares its card with other tenants that YakGrid may need to shed for it.
MULTI_NODE = os.environ.get("YAKGRID_LLM_ADMIT", "").strip().lower() in {"1", "true", "yes"}
# How long a start refused for a full card waits before asking for room again.
NO_ROOM_POLL_S = float(os.environ.get("YAKGRID_LLM_NO_ROOM_POLL_S", "5"))
# How often a request waiting for a remembered fleet node re-reads the view.
FLEET_REMEMBERED_POLL_S = float(os.environ.get("YAKGRID_LLM_FLEET_REMEMBERED_POLL_S", "2"))
# How long BACKGROUND work waits for a fast unit when the only one free has collapsed
# (fleet_rank.SLOW_DECODE_TOK_S). 2026-12-23: the fast host's card was lent to dictation for
# 2.5 minutes and its model came back in 6 s, while requests settled into 25-minute answers here.
SLOW_WAIT_S = float(os.environ.get("YAKGRID_LLM_SLOW_WAIT_S", "180"))
# Long: admission BLOCKS while the broker evicts victims and warms the grant,
# and warming a 15 GB model is minutes, not seconds.
ADMIT_TIMEOUT = float(os.environ.get("YAKGRID_LLM_ADMIT_TIMEOUT", "600"))
# How long a load refused for HOST MEMORY keeps asking while task attempts on
# this machine drain (host_ledger.py), and how often. The ceiling matches the
# proxy timeout's order: past it the caller gets the refusal and its reason.
DRAIN_WAIT_S = float(os.environ.get("YAKGRID_LLM_DRAIN_WAIT_S", "900"))
DRAIN_POLL_S = float(os.environ.get("YAKGRID_LLM_DRAIN_POLL_S", "5"))
# This engine's fleet credential. Sent as Authorization on every /admit; the
# broker resolves the owner above against this token's principal (delegating,
# prefix "" — a mesh-reachable engine relays what its hub asserted). Unset =
# no header, which is exactly right until the token rollout reaches this
# deployment: against a broker with no principals configured the admission
# path is unchanged.
_FLEET_TOKEN = os.environ.get("YAKGRID_LLM_FLEET_TOKEN") or None


def _same_kind_peers() -> "list[tuple[str, str]]":
    """(host_id, base URL) of OTHER live nodes serving our kind, from /peers.

    Excludes us by HOST_ID, which is unique per node (one per card here), not by
    device_id — two nodes can share a device, which is the whole point.
    """
    out: "list[tuple[str, str]]" = []
    for base in BROKER_URLS:
        try:
            rows = httpx.get(f"{base}/peers", timeout=3.0).json()
        except Exception:
            continue
        rows = rows if isinstance(rows, list) else rows.get("peers", [])
        for r in rows:
            if r.get("host_id") == HOST_ID:
                continue                      # ourselves
            # `suspect` is a missed heartbeat, not a death: a node busy serving
            # exactly the unit being asked about is the one most likely to be
            # late. Skipping it made a busy holder look like no holder, and the
            # asker loaded its own copy (the 2026-09-22 eviction). The /health
            # probe in _held_elsewhere is the liveness check; only `mia` is out.
            if r.get("state") not in (None, "fresh", "suspect"):
                continue                      # mia/stale: not somewhere to defer to
            kinds = r.get("kinds") or []
            if kinds and NODE_KIND not in kinds:
                continue
            url = (r.get("peer") or "")
            if url:
                out.append((str(r.get("host_id") or ""),
                            url.rsplit("/livestack", 1)[0]))
        break                                 # first broker that answered
    return out


def _held_elsewhere(unit: str) -> "str | None":
    """A peer of our kind that already HOLDS `unit` — resident or still loading.

    Warm-on-start has to ask this, or a host with one unit flagged
    `warm_on_start` and two nodes reading the same units file loads that unit
    ONCE PER NODE. Neither the planner nor residency alone can answer it:
    `/admit` grants each asker its own free card (a correct answer to "where may
    I put this?", and the wrong question), and `resident` stays false for the
    minutes a 27B takes to load — long enough for the peer to look, see nothing,
    and load its own copy. `loading` is what closes that window.
    """
    for _host, b in _same_kind_peers():
        try:
            h = httpx.get(f"{b}/health", timeout=3.0).json()
        except Exception:
            continue
        u = (h.get("units") or {}).get(unit)
        if isinstance(u, dict) and (u.get("resident") or u.get("loading")):
            return b
    return None


def _same_host(base: str) -> bool:
    """Is this peer on THIS machine (another card's node, another port)?"""
    from urllib.parse import urlparse
    host = (urlparse(base).hostname or "").lower()
    mine = os.environ.get("LIVESTACK_NODE_HOST", "127.0.0.1").strip().lower()
    return host in {mine, "127.0.0.1", "localhost", "::1"}


def _held_on_host(unit: str) -> "str | None":
    """The request path's peer shortcut: a same-HOST peer already holding `unit`
    RESIDENT. Narrower than `_held_elsewhere` on purpose -- that one is
    warm-on-start's (any peer, resident or still loading, to avoid loading a
    second copy); on a request it made a sequential 3 s probe per remote peer
    and forwarded across the mesh on a unit that was only loading. A remote
    holder is the fleet ranking's business (fleet_route), not this shortcut's."""
    for _host, b in _same_kind_peers():
        if not _same_host(b):
            continue
        try:
            h = httpx.get(f"{b}/health", timeout=3.0).json()
        except Exception:
            continue
        u = (h.get("units") or {}).get(unit)
        if isinstance(u, dict) and u.get("resident") and not u.get("loading"):
            return b
    return None


def _peer_at(device_id: str) -> "str | None":
    """The base URL of the node that speaks for this device, when it is not us.

    From the broker's `/peers`, which is the only surface that carries a node's
    URL: `/status` reports device_id, memory and units but no address, so an
    earlier version of this that read `node_url`/`base` off `/status` could
    never match anything and silently never forwarded.

    Without forwarding, a node asked for a unit the planner placed elsewhere
    would load a second copy on its own card — deciding placement again, which
    is the thing admission exists to take away from it.

    A DEVICE IS NOT A NODE. Several livestack nodes share one card — polytts,
    polyasr and this one all register against the same device — so matching on
    device_id alone picks whichever co-tenant the broker happens to list first
    and forwards an LLM request to it. Observed exactly that way: an embeddings
    call granted `node-a/gpu0` was forwarded to the polytts node, which
    has no /v1/embeddings and answered 404 — a reply that looks like the model
    is missing rather than like this node sent it to a TTS server. So a peer
    must also serve OUR kind; one that serves something else is a neighbour on
    the card, not a stand-in for us.
    """
    if not device_id:
        return None
    for base in BROKER_URLS:
        try:
            rows = httpx.get(f"{base}/peers", timeout=3.0).json()
        except Exception:
            continue
        rows = rows if isinstance(rows, list) else rows.get("peers", [])
        # PREFER A POSITIVE MATCH. "Did not say" stayed eligible so an older
        # node that reports no kinds could still be forwarded to — but the
        # broker also lists ALIAS rows (the same server reached by a second
        # address), and those carry no kinds. So the polytts node slipped
        # through its own alias row and answered an embeddings call with a 404.
        # A row that names our kind is always the better answer; an undeclared
        # one is a last resort, not a peer.
        best = None
        for r in rows:
            if r.get("device_id") != device_id:
                continue
            url = (r.get("peer") or "")
            if not url or r.get("device_id") == DEVICE_ID_SELF:
                continue
            kinds = r.get("kinds") or []
            if kinds and NODE_KIND not in kinds:
                continue
            base = url.rsplit("/livestack", 1)[0]
            if kinds:
                return base                   # says it serves our kind
            if best is None and not r.get("alias_of"):
                best = base                   # undeclared, and not a duplicate row
        return best
    return None


# SPECIALIST-ONLY ATTRIBUTES, mirroring the planner's rule (planner.py
# `_specialist_only`): a unit declaring one (e.g. `ocr: true`) serves work
# generic demand can never imply, so a requirement that merely matches
# `class=llm` must never land on it — not via the broker's placement, and not
# via the local resident-reuse path below. Measured 2026-09-19: a generic chat
# request was answered by the OCR unit, which had stopped the resident 27B to
# load. Stating the attribute in the requirement, or naming the unit, still
# works — only generic selection is refused.
# The planner's own list, never a copy: a copy here stayed ("ocr",) while the
# planner learned depth_guide, inpaint and trial, and on 2026-11-22 a `trial`
# unit on node-g answered production `class=llm` demand through this path.
from livestack_node.planner import _SPECIALIST_ONLY_ATTRS as _LOCAL_SPECIALIST_ONLY  # noqa: E402


def _local_satisfies(name: str, requires: dict) -> bool:
    """Does one of THIS node's units meet the requirement?

    Same semantics as the planner's `_unit_satisfies`, including the important
    one: an attribute the unit does not declare is NOT satisfied. Silence is
    not a yes, or an unlabelled unit would answer every question.
    """
    attrs = _attributes_for(SPECS[name]) if name in SPECS else {}
    # A specialist-only attribute must be NAMED to be served by. `_attributes_for`
    # derives class/thinking/tools/vision from the launch line but never `ocr`,
    # so nothing generic can imply it — a unit declaring it that matched on
    # `class=llm` alone would be the Sep 19 poach all over again.
    for attr in _LOCAL_SPECIALIST_ONLY:
        if attr in requires:
            continue
        val = attrs.get(attr)
        if val is True or (isinstance(val, str)
                           and val.strip().lower() in ("true", "1", "yes")):
            return False
    return attrs_meet(attrs, requires) and name not in _too_slow(requires)


def _too_slow(requires: dict) -> "dict[str, str]":
    """{unit: why} for this node's units measured under the caller's speed floor."""
    if _declared_only(requires) == requires:
        return {}
    return _below_floor([{"kind": n, "attributes": _attributes_for(SPECS[n])} for n in SPECS],
                        {n: _inventory_for(n) for n in SPECS}, requires, time.time())


from request_language import (derived_requirements as _derived_requirements,  # noqa: E402
                              expand_clause as _expand_clause, num as _num,
                              requirement_from as _rl_requirement_from,
                              split_clauses as _split_clauses)


def _requirement_from(body_json: dict) -> "dict | None":
    """The request's stated NEED (request_language.requirement_from), with this
    node's adapter names read back as the requirement they stand for."""
    return _rl_requirement_from(
        body_json, lambda model: any(model in (SPECS[n].get("adapters") or {}) for n in SPECS))


def _named_unit(requested: str) -> "str | None":
    """The unit this `model` field NAMES, or None if it names nothing here.

    Separate from `_unit_for_model` because the difference matters: naming a
    unit is a caller's decision and must be honoured, while naming nothing is
    a caller with no opinion and may be resolved however the node likes.
    """
    r = (requested or "").strip()
    if r in SPECS:
        return r
    for name, spec in SPECS.items():
        if spec["model"] == r:
            return name
    # `aliases`: other names callers send for this unit. Without them a caller's
    # own name for a model ("yakgrid-flash-next") is an unknown model, which
    # resolves to the DEFAULT unit -- on a two-unit node, the wrong engine.
    for name, spec in SPECS.items():
        if r and r in (spec.get("aliases") or ()):
            return name
    return None


def _named_route(named: "str | None", requirement) -> "str | None":
    """The unit a NAMED request may be served by elsewhere in the fleet, or None.

    Only a unit named outright (no requirement) whose declared attributes say
    what it is (`class`): the fleet ranking then considers only nodes hosting a
    unit of the same name that meets those attributes, so a named request is
    never answered by a different model."""
    if requirement is not None or named is None or named not in SPECS:
        return None
    return named if _identity_of(named).get("class") else None


# Attributes that describe a unit's CAPACITY on one node, not what the unit is.
_CAPACITY_ATTRIBUTES = frozenset({"max_concurrent"})
# Capabilities derived from other attributes and the units file, not part of what a
# unit IS: `thinking_off` (engines.can_think_off) is new, and a node that does not
# publish it yet still serves the same unit.
_DERIVED_ATTRIBUTES = frozenset({"thinking_off"})


def _identity_of(name: str) -> dict:
    """What a unit IS, for finding the same unit on another node: its attributes
    minus per-node capacity (`max_concurrent` -- node-g's flash_next 3,
    node-a's 1 -- would make the same unit look like another)."""
    return {k: v for k, v in _attributes_for(SPECS[name]).items()
            if k not in _CAPACITY_ATTRIBUTES and k not in _DERIVED_ATTRIBUTES}


def _model_choice(body) -> "str | None":
    """The unit the `model` field CHOOSES, or None when the caller has no
    opinion.

    A unit name, a model id — and the legacy alias `local`, which every
    existing caller sends meaning this node's DEFAULT model. The alias is a
    CHOICE, not "no opinion": a resident flash_next would otherwise answer for
    the 27B through the reuse shortcut with nothing in the exchange saying so
    (yakgrid-engine-units scenario: "Named local still reaches the 27B ...
    never by flash_next"). `_named_unit` stays strict — "does this name a
    UNIT?" — because that answer is needed too ("no opinion must be TELLABLE
    from asked for something"); the alias resolves through `_unit_for_model`,
    which is where its old meaning has always lived."""
    r = str((body or {}).get("model") or "").strip()
    named = _named_unit(r)
    if named is not None:
        return named
    return _unit_for_model(r) if r == "local" else None


def _default_unit() -> "str | None":
    """The unit `default: true` names, else the first declared — what an
    indifferent caller gets, deterministically (never "whichever unit happens
    to be first in the dict this boot")."""
    named = next((n for n in sorted(SPECS, key=_selection_rank)
                  if SPECS[n].get("default")), None)
    return named or next(iter(SPECS), None)


def _unit_for_model(requested: str) -> str:
    """Which declared unit serves this `model` field.

    Accepts the unit name, the model id, or the legacy alias `local`. An
    unknown model resolves to the DEFAULT unit (the `default: true` one, else
    the first declared) rather than erroring, which keeps every existing
    caller — all of which send `local` — working.
    """
    named = _named_unit(requested)
    if named:
        return named
    default = _default_unit()
    # Silent substitution hid a removed unit: on 2026-10-21 a `flash_next` unit
    # had been dropped from the units file, `yakgrid-flash-next` fell through to
    # the default 27B, and the 503 blamed llm_general with nothing saying the
    # caller had asked for something else. Say it once per distinct name.
    if requested and requested != "local" and requested not in _WARNED_UNKNOWN_MODELS:
        _WARNED_UNKNOWN_MODELS.add(requested)
        print(f"[yakgrid-llm] model {requested!r} names no declared unit "
              f"({sorted(SPECS)}); serving it as the default unit {default!r}",
              flush=True)
    return default


_WARNED_UNKNOWN_MODELS: "set[str]" = set()


@app.get("/health")
def health():
    # `loading` is reported alongside `resident` because the two are different
    # answers to "is this unit yours?" and only one of them was visible. A peer
    # deciding whether to warm a unit saw `resident: false` for a unit whose
    # vLLM had been starting for four minutes, concluded nobody had it, and
    # loaded a second copy of a 27B onto the other card. A process that exists
    # but is not yet serving is a CLAIM on that unit, and a claim nobody can see
    # is the same as no claim at all.
    return {"status": "ok", "requests_open": _requests_open(),
            "units": {n: {"model": SPECS[n]["model"],
                          "resident": _vllm_up(name=n),
                          "loading": n in _procs and not _vllm_up(name=n)}
                      for n in SPECS},
            # Single-unit shape, kept so existing health checks still parse.
            "model": SPECS[next(iter(SPECS))]["model"],
            "resident": any(_vllm_up(name=n) for n in SPECS),
            # What a router rollout pins to: the revision this node runs and the
            # routed-request contract it speaks (fleet_route.SUPPORTED_CONTRACT).
            "revision": _REVISION, "contract": _SUPPORTED_CONTRACT,
            # Resident but collapsed: up, and not healthy ({unit: tok/s}, empty when none).
            "slow_units": _slow_units(),
            "region": NODE_REGION or None}


def _card_total_bytes() -> "int | None":
    """The card's total memory from nvidia-smi, or None when unknowable.

    NOT `_device_total_bytes()`: that asks torch, and a first torch.cuda call
    creates a CUDA context in THIS process — hundreds of MB taken from a card
    whose engine leaves ~1 GiB free, to answer a read-only question."""
    dev = (os.environ.get("CUDA_VISIBLE_DEVICES") or CUDA_DEVICE or "0").split(",")[0]
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits",
                              "-i", dev], capture_output=True, text=True, timeout=5)
        return int(float(out.stdout.strip().splitlines()[0]) * (1 << 20)) if out.returncode == 0 else None
    except Exception:
        return None


@app.get("/composition/facts")
def composition_facts(since: float = 0.0, limit: int = 50_000):
    """Everything a composition decision reads from this node: each unit's live
    composition (as launched, not as declared elsewhere), every measured cost
    this host has recorded, the engine facts, and the demand trace since
    `since`. Read-only; the composer (livestack_node/compose.py) decides and
    nothing here applies anything."""
    from livestack_node.demand_log import read_demand
    from livestack_node.vllm_startup import _flag
    units = []
    for name, spec in SPECS.items():
        args = list(spec.get("extra_args") or [])
        units.append({
            "name": name, "model": spec["model"],
            "adapters": {n: r for n, (_, r) in _adapters_for(spec).items()},
            "adapter_paths": dict(spec.get("adapters") or {}),
            # Which unquantized model this served one is a quantization of, as
            # the adapters on disk name it (`base_model_name_or_path`). Declared,
            # because nothing in a quantized checkpoint says so reliably; a unit
            # without it can only be composed with the adapters it already has.
            "lora_base": spec.get("lora_base"),
            "kv_dtype": _flag(args, "--kv-cache-dtype") or "auto",
            "max_model_len": int(spec.get("max_model_len") or 0),
            "max_num_seqs": int(_flag(args, "--max-num-seqs") or 0),
            "gpu_fraction": float(spec.get("gpu_fraction") or 0),
            "extra_args": " ".join(args),
            "residency": str(spec.get("residency") or os.environ.get("YAKGRID_LLM_RESIDENCY", "SOFT_PIN")).upper(),
            "resident": name in getattr(manager, "resident", ()),
            "composition_hash": _COMPOSITION.get(name),
            "measured": getattr(_UNITS.get(name), "measured_cost", None),
        })
    catalogue = []
    root = os.environ.get("YAKGRID_ADAPTER_DIR", "/var/lib/yakgrid/adapters")
    try:
        names = sorted(os.listdir(root))
    except OSError:
        names = []
    for n in names:
        try:
            with open(os.path.join(root, n, "adapter_config.json"), "r", encoding="utf-8") as fh:
                cfg = json.load(fh)
            catalogue.append({"name": n, "path": os.path.join(root, n), "rank": int(cfg["r"]),
                              "lora_base": cfg.get("base_model_name_or_path")})
        except Exception as exc:          # named, not skipped: an unreadable adapter is a finding
            catalogue.append({"name": n, "path": os.path.join(root, n), "error": f"{type(exc).__name__}: {exc}"})
    trace = read_demand(DEMAND.path, since, limit) if DEMAND.enabled else []
    return {
        "host_id": HOST_ID, "device_id": DEVICE_ID_SELF,
        "capacity_bytes": _card_total_bytes(),
        # Engine facts as data: which KV dtypes this host's engine can start
        # with. fp8 needs the gcc-14 NVCC drop-in on node-a, so it is
        # listed only where an operator has said so.
        "kv_dtypes": [d.strip() for d in os.environ.get("YAKGRID_KV_DTYPES", "auto").split(",") if d.strip()],
        "units": units,
        "adapter_catalogue": catalogue,
        "measured_rows": list(_COSTS.load().values()),
        "demand_log": DEMAND.status(),
        "trace": trace, "trace_truncated": len(trace) >= limit,
        "now": time.time(),
    }


def _decision_heads() -> "dict[str, str]":
    """The label heads this node's units register (`"decision_heads": {name: file}`), for options.head.
    A head names the served model it was trained on and is refused on any other (decisions/label_head.py)."""
    return {name: path for spec in SPECS.values() for name, path in (spec.get("decision_heads") or {}).items()}


def _unique_429_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("ambiguous admission response")
    return fields


def _chat_drain(data, retry) -> bool:
    """Match the local serving fence, never a quota or a mixed diagnosis."""
    if retry != {"Retry-After": "5"} or not isinstance(data, dict) or set(data) != {"detail"}:
        return False
    d = data["detail"]
    return (isinstance(d, dict) and set(d) == {"error", "drain_id", "retry_after_s", "reason"}
            and d["error"] == "draining"
            and type(d["retry_after_s"]) is int and d["retry_after_s"] == 5
            and isinstance(d["drain_id"], str) and re.fullmatch(r"[0-9a-f]{12}", d["drain_id"]) is not None
            and isinstance(d["reason"], str) and 0 < len(d["reason"]) <= 256)


@app.post("/v1/classifier")
async def classifier(request: Request):
    """Simple Jev v1 scoring through this node's normal resident-model route."""
    try:
        payload = await request.json()
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail="classifier body must be JSON") from exc
    # Admission belongs to the classifier request, outside the prompt. Each
    # question goes through chat and shares the caller's queue allowance.
    admission = {}
    wait_s = None
    if isinstance(payload, dict):
        try:
            if _URGENCY_FIELD in payload:
                admission[_URGENCY_FIELD] = _urgency_of(payload)
            if "yakgrid_max_wait_s" in payload:
                wait_s = _wait_budget(payload)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        payload = {k: v for k, v in payload.items() if k not in (_URGENCY_FIELD, "yakgrid_max_wait_s")}

    owner = request.headers.get("x-yakgrid-owner")
    authorization = request.headers.get("authorization")

    # UNCONDITIONAL, with the condition in the message. A line that appeared
    # only on refusal could not answer the question this endpoint actually
    # raised — "does the caller present a credential at all?" — until the day
    # somebody turned enforcement on and found out by breaking it.
    principals = _classifier_principals()
    label = _request_log.principal_label(authorization, principals)
    print(f"[classifier] auth={'REQUIRED' if principals is not None else 'off'} "
          f"credential={label or 'none presented'}", flush=True)
    if principals is not None:
        from livestack_node.fleet_auth import AuthError, authenticate
        try:
            # The owner header is the delegated account, checked against the
            # principal's prefix exactly as `/fleet/admit` checks it.
            authenticate(principals, authorization, owner)
        except AuthError as e:
            raise HTTPException(status_code=e.status, detail=e.detail)

    # Each question is a call inside this placement. Losing the route header
    # here allowed the inner chat to place the same request a second time.
    request_id = (request.headers.get("x-request-id") or "").strip() or _new_request_id()
    route = request.headers.get(_ROUTED_HEADER)
    waited_ms = 0.0
    hosts: "set[str | None]" = set()

    async def invoke_chat(body: dict) -> dict:
        nonlocal waited_ms
        headers = {"content-type": "application/json", "x-yakgrid-origin": "classifier",
                   "x-request-id": request_id}
        if route:
            headers[_ROUTED_HEADER] = route
        if receipt:
            headers[_SLOT_RECEIPT] = receipt
        if owner:
            headers["x-yakgrid-owner"] = owner
        if authorization:
            headers["authorization"] = authorization
        client = await _shared_client()
        if wait_s is not None:
            admission["yakgrid_max_wait_s"] = max(0.0, wait_s - waited_ms / 1000)
        # Each classification calls chat over a new HTTP hop. Otherwise the
        # queue sees this node's client as alive even after the reader leaves.
        send = client.post(f"http://127.0.0.1:{NODE_PORT}/v1/chat/completions",
                           json={**body, **admission}, headers=headers)
        try:
            response = await _while_connected(request, send, _discard_response)
        except _CallerGone as e:
            raise HTTPException(status_code=499, detail="the caller went away during classification") from e
        if response.status_code == 429:
            # Chat already returns a FastAPI detail envelope. Wrapping its
            # serialized body in another detail string hid queue admission
            # from classifier clients and charged their circuit breakers.
            text = response.text
            retry = {"Retry-After": response.headers["Retry-After"]} if "Retry-After" in response.headers else None
            try:
                data = json.loads(text, object_pairs_hook=_unique_429_fields) if len(text) <= 1000 else None
            except (ValueError, RecursionError):
                data = None
            detail = data.get("detail") if isinstance(data, dict) else None
            # Only an unstarted single question can yield the whole request.
            # Operator notes and ledger IDs stay on the chat side of this hop.
            if (not hosts and isinstance(questions, dict) and len(questions) == 1
                    and _chat_drain(data, retry)):
                raise HTTPException(status_code=429, headers=retry,
                                    detail={"error": "draining", "retry_after_s": 5})
            if isinstance(detail, dict) and detail.get("error") in (
                    "queue_full", "wait_budget_exceeded", "queue_deadline_exceeded"):
                fields = ("error", "unit", "estimated_wait_s", "estimated_service_s",
                          "max_wait_s", "urgency", "approximate")
                raise HTTPException(status_code=429, headers=retry,
                                    detail={k: detail[k] for k in fields if k in detail})
            raise HTTPException(status_code=429, detail="upstream rate limit", headers=retry)
        if response.status_code >= 400:
            raise HTTPException(status_code=response.status_code, detail=response.text[:1000])
        waited_ms += float(response.headers.get(QUEUE_WAIT_HEADER) or 0)
        hosts.add(response.headers.get(SERVED_BY_HEADER))
        return response.json()

    questions = payload.get("questions") if isinstance(payload, dict) else None
    single = bool(_parse_routed(route) and isinstance(questions, dict) and len(questions) == 1)
    try:
        with _SERVICE_HISTORY.routed_question(single) as receipt:
            answer = await simple_jev_classify(payload, invoke_chat, _decision_heads())
            told = {QUEUE_WAIT_HEADER: str(round(waited_ms))}
            if hosts and None not in hosts:      # every question's host, or no claim at all
                told[SERVED_BY_HEADER] = ", ".join(sorted(hosts))
            return JSONResponse(answer, headers=told)
    except HTTPException as exc:
        # Only the original router handles a stale warm offer. A completed
        # question makes the batch ineligible for a new placement.
        routed = _parse_routed(route)
        if exc.status_code == 409 and not hosts and routed:
            try:
                conflict = json.loads(exc.detail) if isinstance(exc.detail, str) else None
            except (ValueError, RecursionError):
                conflict = None
            if (isinstance(conflict, dict) and conflict.get("error") == "route_contract"
                    and conflict.get("router_version") == routed.version
                    and conflict.get("supported") == _SUPPORTED_CONTRACT):
                return JSONResponse(status_code=409, content={
                    "error": "route_contract", "router_version": routed.version,
                    "supported": _SUPPORTED_CONTRACT})
            if (isinstance(conflict, dict) and conflict.get("error") == "route_stale"
                    and routed.expect == "warm" and conflict.get("request_id") == request_id
                    and conflict.get("reason") in ("unsatisfied", "not_resident", "stepping_aside")):
                return JSONResponse(status_code=409, content={
                    "error": "route_stale", "reason": conflict["reason"], "request_id": request_id})
        raise
    except SimpleJevError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# How long a request waited for its engine slot, told to the caller: waiting is not GPU
# time, and a caller that meters by elapsed time must be able to subtract it. A node that
# only relayed the request passes the serving node's own value through.
QUEUE_WAIT_HEADER = "x-arbiter-queue-wait-ms"
# The fleet host whose engine produced the answer, relayed or not. Absent when this node
# cannot know, so a caller that must keep data on its own hosts can refuse the answer.
# The public router drops every x-yakgrid-* response header.
SERVED_BY_HEADER = "x-yakgrid-served-by"

_DEMAND_PATHS = {"chat/completions", "completions", "embeddings"}


def _note_demand(ctx: dict, outcome: str, status: int, tail: "UsageTail | None" = None) -> None:
    """One demand record for a request this node served or refused itself.
    A request forwarded to a peer is that peer's record, not ours."""
    if ctx.get("path") not in _DEMAND_PATHS:
        return
    if ctx.get("forwarded"):
        if ctx.get("fleet_route", {}).get("chosen"):
            ROUTES.record(**_route_row(ctx, HOST_ID, outcome, status))
        return
    prompt, completion = tail.tokens() if tail is not None else (None, None)
    unit = ctx.get("unit")
    cached, computed = tail.reuse() if tail is not None else (None, None)
    if outcome == "ok" and unit and ctx.get("prefix_state") in ("held", "primed"):
        PRIMED.served(unit, _engine_pid(unit), ctx["prefix"], cached,
                      just_primed=ctx["prefix_state"] == "primed")
    speed = (tail.speed(ctx.get("sent_at")) if tail is not None
             else {"decode_tok_s": None, "first_token_ms": None, "speed_source": None})
    if outcome == "ok" and unit:
        SPEED.observe(unit, speed["decode_tok_s"], speed["first_token_ms"],
                      in_flight=ctx.get("in_flight") or 1)
    DEMAND.record(
        ts=ctx["t0"], unit=unit, composition_hash=_COMPOSITION.get(unit or ""),
        service_price=ctx.get("service_price"), bounded_text=ctx.get("bounded_text"),
        local_queue=ctx["queue_receipt"].snapshot() if "queue_receipt" in ctx else None,
        **({"bounded_generation_sample": True} if ctx.get("bounded_generation_sample") else {}),
        adapter=ctx.get("adapter"), route=ctx.get("route") or ctx.get("path"),
        owner_ns=ctx.get("owner_ns"), principal=ctx.get("principal"),
        requirement_hash=ctx.get("requirement_hash"),
        prompt_tokens=prompt, completion_tokens=completion, n=ctx.get("n"),
        # Prompt tokens the engine reused and read, the handle of the caller's stable
        # part (a hash, never text), and what was done about it (prefix_prime.py).
        cached_tokens=cached, computed_tokens=computed, prefix=ctx.get("prefix"),
        prefix_state=ctx.get("prefix_state"), prime_ms=ctx.get("prime_ms"),
        elapsed_ms=round((time.time() - ctx["t0"]) * 1000, 1),
        # How long this request waited in the unit's queue (design §4a): a
        # demand record that cannot say that cannot show a saturated unit.
        queue_ms=(round(ctx["queue_ms"], 1) if ctx.get("queue_ms") is not None else None),
        # WHY this unit won, when the caller stated a preference (§4b.3): the
        # preference_key receipt, clause by clause.
        preference_receipt=ctx.get("preference_receipt"),
        shortcut=ctx.get("shortcut"),
        # Measured speed and the unit's concurrency when it ran (SpeedStats
        # keeps solo and burst apart; `seed` re-reads these at start).
        decode_tok_s=speed["decode_tok_s"], first_token_ms=speed["first_token_ms"],
        speed_source=speed["speed_source"], in_flight=ctx.get("in_flight"),
        fleet_route=ctx.get("fleet_route"),
        # The id that joins the router's route record to this node's demand
        # record, who routed it here, and why a warm-routed request was refused.
        request_id=ctx.get("request_id"), routed_by=ctx.get("routed_by"),
        route_stale=ctx.get("route_stale"),
        # How long the load waited for task attempts to drain (host_ledger.py).
        drain_ms=ctx.get("drain_ms"),
        **{k: ctx[k] for k in ("drain_id", "drain_error") if k in ctx},
        outcome=outcome, http_status=status)


def _outcome_for(status: int, detail: str = "") -> str:
    if status == 499:
        return "abandoned"
    if status == 503 and "nothing satisfies" in detail:
        return "unsatisfied"
    if status == 503 and detail.startswith("unreachable:"):
        return "unreachable"
    if status in (502, 504):
        return "transport"
    return "refused"


@app.api_route("/v1/{path:path}", methods=["GET", "POST"])
async def proxy(path: str, request: Request):
    """Serve the request and leave one demand record for it, whatever happens."""
    routed = _parse_routed(request.headers.get(_ROUTED_HEADER))
    ctx = {"t0": time.time(), "t0_mono": time.monotonic(), "path": path,
           # Minted by the first node that routes it, then carried unchanged so a
           # router's route record and the target's demand record join on it.
           "request_id": (request.headers.get("x-request-id") or "").strip() or _new_request_id(),
           "routed_in": routed, "routed_by": routed.router_id if routed else None,
           "route": request.headers.get("x-yakgrid-origin"),
           "owner_ns": owner_namespace(request.headers.get("x-yakgrid-owner")),
           # Before any residency check or admission: see `_ensure_on_gpu`.
           "evictions_seen": dict(manager.evictions)}
    try:
        ctx["principal"] = _request_log.principal_label(
            request.headers.get("authorization"), _classifier_principals())
    except Exception:
        ctx["principal"] = None
    if routed is not None and not 1 <= routed.version <= _SUPPORTED_CONTRACT:
        # A router speaking a contract this build does not: refuse, naming both,
        # rather than serving a request whose warm/cold promise we cannot read.
        _note_demand(ctx, "refused", 409)
        return JSONResponse(status_code=409, content={
            "error": "route_contract", "router_version": routed.version,
            "supported": _SUPPORTED_CONTRACT})
    try:
        return await _proxy_impl(path, request, ctx)
    except HTTPException as e:
        _release_slot(ctx)      # idempotent; the stream paths release too
        _note_demand(ctx, _outcome_for(e.status_code, str(e.detail)), e.status_code)
        raise
    except BaseException:
        _release_slot(ctx)      # a request that dies must not hold a queue place
        raise


class _Retargeted:
    """A request re-shaped for its ONE context re-route: same verb, headers and
    query, a body with the need stated as a requirement. Only the body differs;
    everything the caller sent rides along unchanged — and so does the response
    it gets back (bytes, stream or not)."""

    def __init__(self, request: Request, body: bytes):
        self._request = request
        self._body = body
        self.method = request.method
        self.headers = request.headers
        self.query_params = request.query_params

    async def body(self) -> bytes:
        return self._body

    async def is_disconnected(self) -> bool:
        return await self._request.is_disconnected()


_EMBED_VIEW = _EmbedView()


def _embed_node_busy(resp) -> bool:
    """An embed node's admission refusal (`503`, error type `busy`): its lane is
    full RIGHT NOW. Not a fault -- the same request succeeds a moment later."""
    if resp.status_code != 503:
        return False
    try:
        return resp.json().get("error", {}).get("type") == "busy"
    except Exception:
        return False


async def _forward_to_embed_node(nodes: "list[dict]", parsed_body: dict, request: Request,
                                 ctx: dict, requirement: dict):
    """Send an embeddings request to the fleet embed node chosen for it.

    The body is restated in the node's own terms (its model id; ours are
    `require:` strings and `yakgrid_requires`, which it would not know). A dead
    node is a 502 that NAMES it -- an embedding request that vanishes into an
    empty reply is how a search quietly stops being semantic.

    A node's lanes are a SHEDDING admission (`503 busy`, never a wait), so a
    caller that fires more than a lane's worth at once -- entity resolution
    does -- would see the node's limit as its own error. The gateway is where
    queueing belongs: it tries the other nodes of the same model, then retries
    the nearest with backoff until YAKGRID_EMBED_BUSY_WAIT_S (default 30) is
    spent, and only then returns the node's own `busy` answer."""
    ctx["forwarded"] = True           # the node's demand record, not ours
    timeout = httpx.Timeout(float(os.environ.get("YAKGRID_LLM_PROXY_TIMEOUT", "300")))
    deadline = time.monotonic() + float(os.environ.get("YAKGRID_EMBED_BUSY_WAIT_S", "30"))
    delay = 0.05
    refused = None
    async with httpx.AsyncClient(timeout=timeout) as client:
        while True:
            dead, busy_resp = None, None
            for node in nodes:
                out = {k: v for k, v in parsed_body.items() if k != "yakgrid_requires"}
                out["model"] = node["model"]
                print(f"[yakgrid-llm] {requirement} -> {node['model']} @ {node['base']} (fleet embed node)",
                      flush=True)
                try:
                    resp = await _post_embedding(request, client, f"{node['base']}/v1/embeddings",
                                                 json=out, headers={"content-type": "application/json"})
                except _CallerGone as exc:
                    raise HTTPException(status_code=499, detail="caller left during embedding") from exc
                except Exception as e:
                    dead = HTTPException(status_code=502, detail=(
                        f"embed node {node['base']} failed: {type(e).__name__}: {e or '(no message)'}"))
                    continue
                if _embed_node_busy(resp):
                    busy_resp = resp
                    continue
                if resp.status_code >= 500:
                    # It could not serve (no room to load, a crashed worker). Another node of
                    # the same model may hold it; this one is not asked again.
                    refused = resp
                    nodes = [n for n in nodes if n is not node]
                    continue
                return Response(content=resp.content, status_code=resp.status_code,
                                headers={SERVED_BY_HEADER: node["host"]} if node.get("host") else None,
                                media_type=resp.headers.get("content-type", "application/json"))
            if busy_resp is None:
                if refused is not None:     # nobody could serve: the node's own reason
                    return Response(content=refused.content, status_code=refused.status_code,
                                    media_type=refused.headers.get("content-type", "application/json"))
                raise dead                  # every node of the model is down
            if time.monotonic() + delay >= deadline:
                return Response(content=busy_resp.content, status_code=503,
                                media_type=busy_resp.headers.get("content-type", "application/json"))
            await asyncio.sleep(delay)
            delay = min(delay * 2, 0.5)


def _request_principal(request: Request):
    """The `fleet_auth.Principal` the caller's bearer token names, or None
    (auth off, no credential, or an unknown one -- refusing is not this
    function's job; it only resolves an allowance)."""
    try:
        from livestack_node.fleet_auth import bearer_token, principal_for
        table = _classifier_principals()
        token = bearer_token(request.headers.get("authorization"))
        return principal_for(table, token) if table and token else None
    except Exception:
        return None


def _request_regions(request: Request, parsed_body) -> "tuple[list[str] | None, str]":
    """Regions this request may run in: the principal's allowance, narrowed by
    `yakgrid_regions`, never widened (a 403 naming region and allowance)."""
    from livestack_node.fleet_auth import AuthError, effective_regions
    asked = parsed_body.get("yakgrid_regions") if isinstance(parsed_body, dict) else None
    try:
        regions, source = effective_regions(_request_principal(request), asked)
    except AuthError as e:
        raise HTTPException(status_code=e.status, detail=f"yakgrid: {e.detail}")
    return regions, source


NODE_REGION = os.environ.get("LIVESTACK_NODE_REGION", "").strip().lower()


def _git_revision() -> str:
    """The livestack revision this process runs (YAKGRID_LLM_REV overrides)."""
    env = os.environ.get("YAKGRID_LLM_REV", "").strip()
    if env:
        return env
    try:
        # realpath: the deployed script is often a symlink into a worktree.
        return subprocess.run(["git", "-C", os.path.dirname(os.path.realpath(__file__)),
                               "rev-parse", "HEAD"], capture_output=True,
                              text=True, timeout=5).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


_REVISION = _git_revision()


def _local_resident(requirement, prefer, unit, regions) -> list:
    """The resident, running units here that meet the requirement, in a region
    the request allows."""
    if regions and NODE_REGION not in regions:
        return []
    cands = ([n for n in _ordered(prefer) if _local_satisfies(n, requirement)]
             if requirement is not None else [unit])
    return [n for n in cands if n in getattr(manager, "resident", ()) and _vllm_up(name=n)
            and not _stepping_aside(n)]


def _local_ready(requirement, prefer, unit, regions, urgency="normal", short=False) -> bool:
    """Can THIS node offer resident, UNSATURATED service: a resident, running
    unit that meets the requirement, in a region the request allows, with a free
    slot. False sends the request to be ranked over the fleet.

    A full unit is not ready. Until 2026-11-25 this said yes to a resident unit
    whatever its queue, so the busy node never asked the fleet: every llm request
    queued behind node-g's 2 slots (one held a ~60 s reasoning call) while the
    same model sat unloaded on node-h (measured load 4 s) and the tower's second
    card. The ranking decides; a full unit still wins when nothing finishes sooner,
    and the request then queues here exactly as before."""
    return any(_QUEUES.has_capacity(n, _max_concurrent(n), urgency, short)
               for n in _local_resident(requirement, prefer, unit, regions))


def _local_saturated(requirement, prefer, unit, regions, urgency="normal", short=False) -> bool:
    """Resident here, but every satisfying unit is full: the trigger is named
    `saturated` rather than `no_warm_local`, so a route record says which."""
    resident = _local_resident(requirement, prefer, unit, regions)
    return bool(resident) and not any(_QUEUES.has_capacity(n, _max_concurrent(n), urgency, short) for n in resident)


def _local_slow(requirement, prefer, unit, regions, tokens) -> bool:
    """Every resident unit here that could serve this has a MEASURED decode rate that
    collapsed, and the answer is long enough to matter. A free slot on such a unit is
    not readiness: the request is ranked by finish time, and stays if nothing is sooner."""
    resident = _local_resident(requirement, prefer, unit, regions)
    tokens = tokens or _DEFAULT_EXPECTED_TOKENS
    return bool(resident) and all(_slow_answer_s(_inventory_for(n), tokens, time.time()) for n in resident)


_SLOW_SAID: "dict[str, float]" = {}


def _slow_units() -> dict:
    """Resident units whose measured decode rate has collapsed: {unit: tok/s}."""
    out = {}
    for n in list(getattr(manager, "resident", ()) or ()):
        rate = _current_decode(_inventory_for(n), time.time()) if n in SPECS else None
        if rate and rate < _SLOW_DECODE_TOK_S:
            out[n] = rate
    return out


def _say_slow() -> None:
    """One fault line per collapsed unit every 10 minutes, whoever is asking."""
    for n, rate in _slow_units().items():
        if time.time() - _SLOW_SAID.get(n, 0.0) >= 600:
            _SLOW_SAID[n] = time.time()
            print(f"[yakgrid-llm] FAULT slow_unit: {n} decodes {rate} tok/s (healthy is over "
                  f"{_SLOW_DECODE_TOK_S:.0f}); long answers are routed past it", flush=True)


def _stale_response(ctx: dict, reason: str, detail: str = ""):
    """A warm-routed request this node cannot serve warm: 409 BEFORE any body
    byte. Nothing is admitted, loaded or forwarded -- the router's view was
    stale, and the router (not this node) decides what to do about it."""
    ctx["route_stale"] = reason
    _note_demand(ctx, "route_stale", 409)
    return JSONResponse(status_code=409, content={
        "error": "route_stale", "reason": reason, "detail": detail,
        "node": SELF_BASE, "request_id": ctx.get("request_id")})


# A health answer is valid for this resident alone. A new process or an
# evict/reload during the HTTP read invalidates the observation.
def _same_resident(name, stamp):
    return (name in manager.resident
            and stamp == (manager.evictions.get(name, 0), _engine_pid(name)))


# Only in-progress work is shared. Keys belong to one loop and one unit.
# All access for a key, including removal, runs on that loop.
_WARM_READS = {}


async def _warm_read(name, stamp):
    loop = asyncio.get_running_loop()
    key = (loop, name)
    prior = _WARM_READS.get(key)
    if prior is None or prior[1].done():
        probe = asyncio.create_task(_off_loop(lambda: _vllm_up(name=name)))
        _WARM_READS[key] = (stamp, probe)

        def finished(done):
            if _WARM_READS.get(key, (None, None))[1] is done:
                del _WARM_READS[key]
            # Readers can all disconnect before this thread finishes.
            if not done.cancelled() and (error := done.exception()) is not None:
                print(f"[yakgrid-llm] readiness for {name} failed: {type(error).__name__}", flush=True)

        probe.add_done_callback(finished)
    else:
        observed, probe = prior
        if observed != stamp:
            return False
    # Cancelling one caller must not cancel another caller's engine check.
    return await asyncio.shield(probe)


async def _warm_candidates(cands, seen):
    ready = {}
    for name in dict.fromkeys(cands):
        stamp = (seen.get(name, 0), _engine_pid(name))
        if _same_resident(name, stamp) and await _warm_read(name, stamp):
            ready[name] = stamp
    # Another candidate's probe may have yielded after the first answered.
    return {n: stamp for n, stamp in ready.items() if _same_resident(n, stamp)}


async def _off_loop(fn):
    """Run a blocking call (broker HTTP, peer probes) on a worker thread, so the
    loop keeps relaying the streams already in flight while it waits."""
    return await asyncio.get_running_loop().run_in_executor(None, fn)


class SseStamper:
    """Adds `"yakgrid": {"t_ms": N}` to every `data:` JSON chunk of an SSE stream.

    N is integer milliseconds from when this node received the request to when
    it received the chunk's bytes from the engine. A lossy link between this
    node and the caller delivers a smooth stream in bursts; with the generation
    time on each chunk a client can re-pace it (an RTP-style playout buffer).
    The stamp is taken when the bytes arrive, before anything is held back here:
    only a line split across reads waits, for the read that completes it.

    `data: [DONE]`, comments, `event:` lines and any non-JSON payload pass
    through byte-for-byte; a chunk that already carries a `yakgrid` object keeps
    its other keys. Unknown top-level fields are tolerated by the OpenAI-
    compatible parsers our clients use (AI SDK `looseObject`, serde's default).
    """

    def __init__(self, t0: float, clock=time.monotonic):
        self._t0 = t0
        self._clock = clock
        self._buf = b""

    def feed(self, chunk: bytes) -> bytes:
        t_ms = max(0, int((self._clock() - self._t0) * 1000))
        data = self._buf + chunk
        cut = data.rfind(b"\n") + 1
        self._buf = data[cut:]
        if not cut:
            return b""
        return b"".join(self._line(l, t_ms) for l in data[:cut].splitlines(keepends=True))

    def flush(self) -> bytes:
        rest, self._buf = self._buf, b""
        return self._line(rest, max(0, int((self._clock() - self._t0) * 1000))) if rest else b""

    @staticmethod
    def _line(line: bytes, t_ms: int) -> bytes:
        if not line.startswith(b"data:"):
            return line
        body = line[5:]
        end = body[len(body.rstrip(b"\r\n")):]
        payload = body[:len(body) - len(end)].strip()
        if not payload.startswith(b"{"):
            return line
        try:
            obj = json.loads(payload)
        except ValueError:
            return line
        if not isinstance(obj, dict):
            return line
        prev = obj.get("yakgrid")
        obj["yakgrid"] = {**(prev if isinstance(prev, dict) else {}), "t_ms": t_ms}
        return b"data: " + json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode() + end


# NO GENERATION WITHOUT A READER, AND NONE WITHOUT AN END (2026-11-24).
#
# Measured on node-a: a caller that gave up while its request waited in the queue was still sent to the
# engine afterwards, and a caller that disconnected mid-generation left the engine generating — with no max_tokens,
# llama.cpp's n_predict is -1, and two such orphans held both Inkling slots for over an hour (34k and 26k tokens)
# while every other caller timed out behind them. Three bounds, each enough on its own for one of the paths:
#   - every chat/completions request gets an output bound when it names none (YAKGRID_LLM_DEFAULT_MAX_TOKENS);
#   - a request whose caller left while it was queued is not sent;
#   - while the engine works on a request (a non-streamed one sends nothing until it is done, so the response
#     stream cannot notice the caller leaving), the caller is checked every second and the upstream request is
#     cancelled when it has gone.
_DEFAULT_MAX_TOKENS = int(os.environ.get("YAKGRID_LLM_DEFAULT_MAX_TOKENS", "4096"))


def _bound_output(path: str, parsed_body, body: bytes) -> bytes:
    """The request with an output bound: unchanged when it names one, or is not a completion."""
    if not isinstance(parsed_body, dict) or path.strip("/") not in ("chat/completions", "completions") \
            or any(k in parsed_body for k in ("max_tokens", "max_completion_tokens", "n_predict")):
        return body
    bounded = json.loads(body)
    bounded["max_tokens"] = _DEFAULT_MAX_TOKENS
    return json.dumps(bounded).encode()


async def _caller_gone(request) -> bool:
    check = getattr(request, "is_disconnected", None)
    return bool(check and await check())


def _engine_pid(unit: str):
    """The engine process a primed prefix lives in (None: not started by this node)."""
    return getattr(_procs.get(unit), "pid", None)


async def _prime_prefix(client, unit: str, path: str, body: bytes, mark, headers: dict, ctx: dict) -> None:
    """Read the caller's stable part on its own first, when this engine needs that and
    has not done it. A hint: whatever goes wrong here, the request is still sent."""
    engine = _engine_for(SPECS[unit])
    if mark is None or not engine.primes_prefix or path.strip("/") != "chat/completions":
        return
    built = _prefix.prime_body(json.loads(body), mark)
    if built is None:
        return
    ctx["prefix"], prime = built
    pid = _engine_pid(unit)
    ctx["prefix_state"] = state = PRIMED.state(unit, pid, ctx["prefix"])
    if state != "new":
        return
    started = time.monotonic()
    try:
        r = await client.post(f"{_base_of(unit)}/v1/{path}", json=prime, headers=headers,
                              timeout=_prefix.PRIME_TIMEOUT_S)
        r.raise_for_status()
        PRIMED.mark(unit, pid, ctx["prefix"], int(r.json()["usage"]["prompt_tokens"]))
        ctx["prefix_state"] = "primed"
    except Exception as e:
        ctx["prefix_state"] = "prime_failed"
        print(f"[yakgrid-llm] {ctx.get('request_id')}: priming {ctx['prefix']} on {unit} failed "
              f"({type(e).__name__}: {e or 'no message'}); served without it", flush=True)
    ctx["prime_ms"] = round((time.monotonic() - started) * 1000, 1)


async def _send_while_caller_waits(client, req, request):
    return await _while_connected(request, client.send(req, stream=True), _discard_response)


def _and_derived(requirement: dict, derived: dict) -> dict:
    """The caller's need ANDed with what the request itself implies. A caller
    clause the request contradicts makes it unsatisfiable: overwriting it served
    `require:class=nosuchthing` as class=llm with a 200 (zz-whitby 2026-12-02)."""
    clash = {k: (requirement[k], v) for k, v in derived.items()
             if k in requirement and requirement[k] != v}
    if clash:
        raise HTTPException(status_code=503, detail=(
            f"nothing satisfies {requirement}: this request itself needs "
            + ", ".join(f"{k}={v!r} (asked {mine!r})" for k, (mine, v) in clash.items())))
    return {**requirement, **derived}


async def _proxy_impl(path: str, request: Request, ctx: dict):
    """OpenAI-compatible surface. Every call goes through `manager.ensure`, so a
    request against an evicted unit reloads it through YakGrid's admission
    (which makes room first) rather than racing the planner."""
    body = await request.body()
    # Route by the requested model, so one node can serve several. The unit is
    # ensured BEFORE the request goes anywhere: a call against an evicted unit
    # reloads it through YakGrid's admission (which makes room first) rather
    # than racing the planner.
    unit = next(iter(SPECS))
    requirement = None
    prefer: "list[dict]" = []
    parsed_body = None
    prefix_mark = None      # where the caller's stable prompt part ends (prefix_prime.py)
    regions, ctx["regions_source"] = None, "none"
    named = None            # the unit the caller's `model` CHOSE (None: no opinion)
    if body:
        try:
            parsed_body = json.loads(body)
        except Exception:
            parsed_body = None            # not JSON: forward untouched, as before
        if isinstance(parsed_body, dict):
            # Samples requested: absent means 1 (the OpenAI default), which is
            # known, not unknown. vLLM runs and counts each sample as its own
            # request, so without this a demand record for the hub's n=12 chip
            # call reads as one request where the engine did twelve.
            try:
                ctx["n"] = int(parsed_body.get("n") or 1)
            except (TypeError, ValueError):
                ctx["n"] = None
            # A malformed requirement is a 400 and must NOT be swallowed here.
            # `except Exception: pass` used to catch it and fall through to "the
            # first declared unit", so a caller that asked for 27B and typoed the
            # clause got a 4B model and a 200.
            requirement = _requirement_from(parsed_body)
            # `prefer` beside `yakgrid_requires`: an ORDERING over whatever
            # satisfies the requirement (design §4b.3), same vocabulary as
            # fleet_rank's `prefer`. Malformed is a 400 the caller can fix —
            # swallowing it would answer a request they did not ask.
            try:
                prefer = _prefer_from(parsed_body)
            except _PreferenceError as e:
                raise HTTPException(status_code=400, detail=f"yakgrid: {e}")
            regions, ctx["regions_source"] = _request_regions(request, parsed_body)
            try:
                _wait_budget(parsed_body)
                prefix_mark = _prefix.parse(parsed_body)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))
            derived = _derived_requirements(path, parsed_body)
            named = _model_choice(parsed_body)
            if requirement is not None and derived:
                # Derived clauses are ANDed in and may only make the query
                # STRICTER. A caller cannot declare `vision: false` to escape
                # having sent an image.
                # ...and a caller clause the derived one CONTRADICTS makes the
                # request unsatisfiable: overwriting it served
                # `require:class=nosuchthing` as class=llm with a 200 (zz-whitby
                # 2026-12-02), when nothing satisfies it.
                requirement = _and_derived(requirement, derived)
            elif requirement is None and named:
                # A CALLER THAT NAMES A UNIT HAS CHOSEN ONE.
                #
                # `derived` is non-empty for every chat request — the path
                # alone yields `class=llm` — so ANDing it in unconditionally
                # made `requirement` non-None for ALL of them, the `model`
                # field was never read, and the request was resolved as "any
                # unit of class llm", preferring one already resident.
                #
                # Measured on node-a 2026-09-18: a request naming
                # `llm_title` (a 27B) was answered by `llm_small` (a 9B) with
                # 200 OK and nothing in the exchange saying so, because the 9B
                # was the warm one. The caller's own words were discarded by
                # the machinery meant to add to them.
                #
                # So a named unit IS the selection; what the request implies is
                # CHECKED against it rather than used to re-pick. A named unit
                # that cannot do what the request needs is an error the caller
                # can act on, not a silent reroute to one that can.
                unit = named
                # Said, not refused. `_local_satisfies` treats an undeclared
                # attribute as unmet — rightly, for a search over units — but
                # a unit's attribute list is routinely thinner than the unit:
                # `llm_title` serves tools through `--enable-auto-tool-choice`
                # and declares no `tools` attribute. Turning that into a 400
                # would break working callers over a declaration gap, so the
                # caller's choice stands and the gap is printed for whoever
                # maintains the units file.
                unmet = {k: v for k, v in (derived or {}).items()
                         if not _local_satisfies(named, {k: v})}
                if unmet:
                    print(f"[yakgrid-llm] {named} was named explicitly and does not declare "
                          f"{unmet}, which this request implies — serving it anyway. State a "
                          f"requirement instead of a model name to have the planner choose.",
                          flush=True)
            elif requirement is None:
                requirement = derived or None
                if requirement is None:
                    unit = _unit_for_model(parsed_body.get("model", ""))
    # AN EMBEDDING NEED NO LOCAL UNIT MEETS goes to the embed node on the mesh
    # that does (fleet_embed.py). There is nothing to admit -- those nodes serve
    # from their own process -- so this runs BEFORE admission, which would
    # answer "no unit satisfies" for a node it does not place. It is a pure
    # extension: a local unit that meets the need still wins, and when no fleet
    # node meets it either, the request falls through to the refusal it always
    # got.
    if (path == "embeddings" and requirement is not None and isinstance(parsed_body, dict)
            and not any(_local_satisfies(n, requirement) for n in SPECS)):
        try:
            nodes = _pick_embed_all(requirement, await _EMBED_VIEW.get(
                lambda: _fetch_fleets(BROKER_URLS, httpx.get)))
        except AmbiguousEmbedder as e:
            raise HTTPException(status_code=400, detail=f"yakgrid: {e}")
        if nodes:
            return await _forward_to_embed_node(nodes, parsed_body, request, ctx, requirement)
    # ADMISSION FIRST, then load. Loading straight off the request is how a node
    # ends up starting vLLM into whatever memory happens to be free, with 10 GB
    # of idle ASR and TTS on the card that nobody ever asked to move:
    #
    #   ValueError: Free memory on device cuda:0 (6.9/23.56 GiB) on startup is
    #   less than desired GPU memory utilization (0.62, 14.61 GiB)
    #
    # `admit` asks YakGrid to make room and returns WHERE it granted. The broker
    # evicts victims and warms the grant before it answers, so by this point the
    # unit is resident on the granted device. Two consequences worth stating:
    # the placement is the planner's, not this node's, and a broker that does
    # not answer degrades to loading locally exactly as before.
    # Admission is for LOADING. A unit already resident here has been through it
    # and is serving; asking the planner for permission to use what is already
    # on the card turns a working model into a 503 on every request — observed
    # exactly that way, a benchmark refused against its own loaded model.
    # A WARM-ROUTED REQUEST IS SERVED RESIDENT-ONLY, OR REFUSED. The router's
    # view said a resident unit here would meet the request; this node is the
    # authority on whether that is still true. Anything else -- the unit was
    # evicted or no longer meets the requirement -- is `409
    # route_stale` before any body byte, and never an admission, a load or a
    # forward: a stale view must not become a surprise model load on a node the
    # router chose for being warm. A cold-routed (or unmarked) request keeps
    # today's behaviour.
    routed_in = ctx.get("routed_in")
    queue_reader = request if path in ("chat/completions", "completions") else None
    warm_only = routed_in is not None and routed_in.expect == "warm"
    if warm_only:
        cands = ([n for n in _ordered(prefer) if _local_satisfies(n, requirement)]
                 if requirement is not None else [unit])
        try:
            if await _caller_gone(queue_reader):
                raise _CallerGone()
            ready = await _while_connected(
                queue_reader, _warm_candidates(cands, ctx["evictions_seen"]), _nothing_held)
            if await _caller_gone(queue_reader):
                raise _CallerGone()
        except _CallerGone as exc:
            raise HTTPException(status_code=499, detail="caller left during warm readiness") from exc
        up = [n for n in ready if _same_resident(n, ready[n])]
        stale, slot = None, None
        if not cands:
            stale = "unsatisfied"
        elif not up:
            stale = "not_resident"
        elif all(_stepping_aside(n) for n in up):
            stale = "stepping_aside"        # the router asks the copy that is staying
        else:
            up = [n for n in up if not _stepping_aside(n)]
            # A resident offer owns a bounded queue. Saturation is not stale
            # capability and must not trigger a cold replica elsewhere.
            unit = min(up, key=lambda n: _QUEUES.status(n, _max_concurrent(n))["estimated_wait_s"])
            slot = await _queue_admit(unit, parsed_body, ctx, queue_reader)
        if stale:
            return _stale_response(ctx, stale)
        ctx["queue_slot"], ctx["queue_ms"] = slot, slot.queue_ms
        try:
            ctx["in_flight"] = int(_QUEUES.status(unit, _max_concurrent(unit))["in_flight"])
        except Exception:
            ctx["in_flight"] = None
        if ctx.get("bounded_text") and ctx["service_price"]["limit"] == 200:
            ctx["generation_revision"] = _model_revision(unit)
        ctx["shortcut"] = "warm-routed"
        already_here = True
    else:
        already_here = unit in getattr(manager, "resident", ()) and _vllm_up(name=unit)
    # A SPEED PREFERENCE IS A FLEET QUESTION (fleet_route.py). Everything below
    # answers within this host; a caller that asked for the fastest decode
    # wants the node whose unit has MEASURED fastest, wherever it is. Asked
    # first, so a slower resident unit here does not win on being here — the
    # ranking still puts a warm node ahead of a cold one, so a request only
    # travels to pay a load when nothing warm anywhere can serve it.
    fleet_target, fleet_expect, view = None, "cold", None
    trigger = None
    try:
        urgency = _urgency_of(parsed_body if isinstance(parsed_body, dict) else None)
        short = ctx.get("path") == "chat/completions" and _bounded_text(parsed_body)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # A caller that NAMED a unit chose it: "nothing warm here" is never a reason
    # to answer with whichever OTHER model is warm elsewhere. It is a reason to
    # use the SAME unit warm elsewhere before cold-loading a second copy here:
    # the fleet is asked only for nodes hosting a unit of that name AND meeting
    # its declared attributes (`_named_route`). 2026-11-03, node-a:
    # with flash_next the default, every `model: "local"` here tried to cold-load
    # a 45 GB-RAM copy on a box already short of RAM, while node-g held one
    # warm. If nothing elsewhere has it, the ranking answers "here" and the
    # unit loads here exactly as before.
    named_route = _named_route(named, requirement)
    if FLEET_URL and not warm_only:
        routable = named is None or requirement is not None or named_route is not None
        trigger = _wants_fleet_route(
            prefer, request.headers,
            no_warm_local=routable and not _local_ready(requirement, prefer, unit, regions, urgency, short),
            saturated=routable and _local_saturated(requirement, prefer, unit, regions, urgency, short),
            slow=routable and _local_slow(requirement, prefer, unit, regions, _expected_tokens(parsed_body)))
    if trigger:
        _say_slow()
    route_require = requirement if named_route is None else _identity_of(named_route)
    route_kind = {"kind": named_route} if named_route is not None else {}
    if short and parsed_body["max_tokens"] == 200:
        route_kind["bounded_generation"] = True
    if trigger:
        view = await _off_loop(lambda: _as_seen_by(_view_with_self(_fleet_view(FLEET_URL)), urgency, short))
        if view is None:
            ctx["fleet_route"] = {"decision": "no fleet view", "fleet": FLEET_URL,
                                  "trigger": trigger, "request_id": ctx["request_id"]}
        else:
            fleet_target, ctx["fleet_route"] = _fleet_choose(
                view, route_require, prefer, SELF_BASE,
                expected_tokens=_expected_tokens(parsed_body), regions=regions, **route_kind)
        # ONLY A COLLAPSED UNIT IS FREE, AND A FAST ONE IS COMING BACK: background work
        # waits for it, at most half its own budget, and then takes what there is.
        rec = ctx["fleet_route"]
        if urgency == "background" and rec.get("fast_but_unavailable"):
            try:
                patience = min(SLOW_WAIT_S, _wait_budget(parsed_body) / 2, rec["slow_answer_s"] / 2)
            except ValueError:
                patience = 0.0
            waited_from = time.time()

            async def fast_one():
                nonlocal view, fleet_target
                while (ctx["fleet_route"].get("fast_but_unavailable")
                       and time.time() - waited_from + FLEET_REMEMBERED_POLL_S <= patience):
                    await asyncio.sleep(FLEET_REMEMBERED_POLL_S)
                    polled = await _off_loop(
                        lambda: _as_seen_by(_view_with_self(_fleet_view(FLEET_URL)), urgency, short))
                    if polled is not None:
                        view = polled
                        fleet_target, ctx["fleet_route"] = _fleet_choose(
                            view, route_require, prefer, SELF_BASE,
                            expected_tokens=_expected_tokens(parsed_body), regions=regions,
                            **route_kind)

            try:
                await _while_connected(queue_reader, fast_one(), _nothing_held)
            except _CallerGone as e:
                raise HTTPException(status_code=499,
                                    detail="the caller went away while waiting for a fast unit") from e
            waited = time.time() - waited_from
            if "yakgrid_max_wait_s" in parsed_body:
                # The wait came out of the caller's own allowance, here and wherever it goes.
                parsed_body = {**parsed_body, "yakgrid_max_wait_s":
                               max(0.0, _wait_budget(parsed_body) - waited)}
                body = json.dumps(parsed_body).encode()
            ctx["fleet_route"]["waited_for_fast_s"] = round(waited, 1)
        # NOT ADVERTISED IS NOT UNDECLARED. A need no unit here meets, with no
        # target in the live view (or no view at all: the fleet broker answered
        # slowly), may still be met by a unit the view showed minutes ago and has
        # dropped while its node restarts: wait for it within the caller's budget,
        # re-reading the view. A need nothing ever declared meets is refused at
        # once, as before (zz-whitby 2026-12-02: both).
        if (not fleet_target and requirement is not None
                and not any(_local_satisfies(n, requirement) for n in SPECS)):
            known, _ = _fleet_choose(
                _view_with_self(_with_recent(view, FLEET_URL)), route_require, prefer, SELF_BASE,
                expected_tokens=_expected_tokens(parsed_body), regions=regions, **route_kind)
            if known:
                try:
                    budget = min(_wait_budget(parsed_body), max(0.0, ADMIT_TIMEOUT - 30.0))
                except ValueError:
                    budget = 0.0
                waited_from = time.time()
                print(f"[yakgrid-llm] {route_require}: met only by {known}, not in the live "
                      f"fleet view; waiting up to {budget:.0f}s for it", flush=True)
                while not fleet_target and time.time() - waited_from < budget:
                    await asyncio.sleep(FLEET_REMEMBERED_POLL_S)
                    polled = await _off_loop(lambda: _view_with_self(_fleet_view(FLEET_URL)))
                    if polled is not None:
                        view = polled
                        fleet_target, ctx["fleet_route"] = _fleet_choose(
                            view, route_require, prefer, SELF_BASE,
                            expected_tokens=_expected_tokens(parsed_body), regions=regions,
                            **route_kind)
                ctx["fleet_route"]["waited_for_remembered_s"] = round(time.time() - waited_from, 1)
            # STILL NOTHING, BUT SOMETHING DID MEET IT: an outage, not a bad requirement.
            # A unit the fleet declared within the last week and no longer shows is named,
            # with when it was last seen, so a caller can tell "the host is gone" from "no
            # such model" (xc-tower-ubuntu 2026-12-03: 20 minutes off the mesh read as
            # "nothing satisfies" to histo's critic).
            if not fleet_target:
                lost, _ = _fleet_choose(
                    _view_with_self(_with_recent(view, FLEET_URL, max_age_s=_OUTAGE_REMEMBER_S)),
                    route_require, prefer, SELF_BASE,
                    expected_tokens=_expected_tokens(parsed_body), regions=regions, **route_kind)
                gone = _absent_since(view, FLEET_URL, lost) if lost else None
                if gone:
                    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(gone["last_seen"]))
                    ctx["fleet_route"] = {**(ctx.get("fleet_route") or {}), "unreachable": gone}
                    raise HTTPException(
                        status_code=503, headers={"Retry-After": "30"},
                        detail=(f"unreachable: {route_require} is met by "
                                f"{', '.join(gone['units'])} on {gone['host']}, absent from the "
                                f"fleet view since {since} ({gone['absent_s']:.0f}s): an outage, "
                                f"not a requirement nothing meets"))
        if view is not None:
            age = _view_age_s(FLEET_URL)
            ctx["fleet_route"].update(
                trigger=trigger, request_id=ctx["request_id"],
                regions_source=ctx.get("regions_source"),
                view_age_s=age, view_stale=bool(age is not None and age > 10.0))
            fleet_expect = ctx["fleet_route"].get("expect") or "cold"
            if (not fleet_target and regions
                    and ctx["fleet_route"]["decision"] == "no fleet target"):
                # Serving here would break the region policy, and nowhere in
                # policy can serve it: refuse, naming the rule.
                raise HTTPException(
                    status_code=503,
                    detail=f"yakgrid: no llm target in {'/'.join(regions)}: "
                           f"{ctx['fleet_route'].get('reason')}")
        if fleet_target:
            print(f"[yakgrid-llm] fleet route ({trigger}): "
                  f"{(f'unit {named_route} ' if named_route else '')}{route_require or 'class=llm'} "
                  f"prefer {[c.get('metric') for c in prefer]} -> {fleet_target}",
                  flush=True)
            local = next((n for n in _ordered(prefer)
                          if requirement is None or _local_satisfies(n, requirement)), None)
            unit, already_here = (local or unit), False
    # A requirement is resolved by the planner — EXCEPT when a unit already
    # resident on this node satisfies it.
    #
    # `admit` conflates two questions: "which unit satisfies this?" and "where
    # may it be placed?". For a resident unit the second has already been
    # answered — it is on the card, serving. Asking again makes the planner try
    # to place a 21 GB model onto a card that same model fills, which it
    # correctly refuses: `the planner could not place it on any device`. Every
    # declarative request then 503s on a healthy node, which is precisely the
    # failure the comment above describes ("a benchmark refused against its own
    # loaded model") — reintroduced here for the requirement path.
    #
    # So: satisfied locally AND resident => serve it. Otherwise the planner
    # decides, exactly as before. Placement authority is unchanged; what is
    # removed is asking permission for a placement that already happened.
    if requirement is not None and not fleet_target and not warm_only:
        # POLICY (not an accident of the fix below): among units that satisfy
        # the requirement, REUSE ONE THAT IS ALREADY RESIDENT. An eviction and
        # reload of a 27B measured ~50.7 s on this node, and a caller that
        # stated no preference between two interchangeable units has no basis
        # to want that. Deliberately NOT a caller-settable `prefer`: the broker
        # knows residency and transition cost, the caller does not, and a knob
        # here would let one indifferent request cost everyone 50 s.
        #
        # Consequence worth stating: once an alternative is warm, indifferent
        # traffic follows it and does not swap back. Only a HARD requirement
        # that the resident unit fails will pay for a swap.
        local = next((n for n in _ordered(prefer)
                      if _local_satisfies(n, requirement)
                      and n in getattr(manager, "resident", ())
                      and _vllm_up(name=n)), None)
        # Residency remains valid when the batch fills. Admit to that unit's
        # bounded queue instead of asking the placement planner for a replica.
        if local is not None and not _QUEUES.has_capacity(local, _max_concurrent(local), urgency, short):
            ctx["shortcut"] = f"resident {local}: queued within caller wait budget"
        if local:
            unit, already_here = local, True
        else:
            already_here = False
    # A PEER ALREADY HOLDING A SATISFYING UNIT NEEDS NO ADMISSION. Admission is
    # for LOADING (above); a copy resident on a peer of our kind was admitted
    # when it loaded. Asking again blocked every such request on the planner
    # for ~4.5 s before the forward below -- measured 2026-09-22 on
    # node-a, where every request entering via the GPU-0 node for the
    # 27B held by the GPU-1 node took 5.19 s against 0.27 s direct, and the
    # typed-decision classifier enters that way. Same holder check as before,
    # just asked first; placement authority is unchanged for anything that
    # actually has to load.
    held_peer = None
    if not already_here and not fleet_target:
        cands = ([n for n in _ordered(prefer) if _local_satisfies(n, requirement)]
                 if requirement is not None else [unit])
        for n in cands:
            h = await _off_loop(lambda n=n: _held_on_host(n))
            if h:
                unit, held_peer = n, h
                ctx["shortcut"] = "same-host peer"
                break
    granted, degraded, refused = None, None, None
    if not already_here and not held_peer and not fleet_target and (requirement is not None or len(SPECS) > 1 or MULTI_NODE):
        # WHO IS ASKING, asserted by the hub that authenticated this caller and
        # relayed here as X-YakGrid-Owner (see YAKGRID.md, "Who is asking").
        # The header is an ASSERTION, not a credential: this engine is reachable
        # only on the mesh, so it is trusted to relay what its hub vouched for,
        # and the fleet broker resolves the owner against THIS engine's
        # delegating token. Absent header => the caller was anonymous to the
        # hub too, and the admission is charged to the engine's own identity,
        # marked owner_asserted=False so the ledger can tell the two apart.
        # A requirement does not yet name a unit. A node drain still
        # covers it, including time spent waiting for a cold placement.
        _check_drain(ctx, unit if requirement is None else "")
        # The planner knows what units declare, not how fast they are: asked by need alone it
        # grants the very unit the floor ruled out. Name one that meets it, or refuse here.
        ask_kind, ask_requires = (unit, None) if requirement is None else ("", _declared_only(requirement))
        slow = _too_slow(requirement or {})
        slow = {n: why for n, why in slow.items() if _local_satisfies(n, ask_requires or {})}
        if slow:
            ask_kind = next((n for n in _ordered(prefer) if _local_satisfies(n, requirement)), "")
            if not ask_kind:
                raise HTTPException(status_code=503, detail=f"too slow: {next(iter(slow.values()))}")
            ask_requires = None
        asserted = (request.headers.get("x-yakgrid-owner") or "").strip()
        try:
            # OFF THE LOOP: admission is blocking HTTP, and the broker planning
            # it probes this very node's /livestack/residence. Run on the loop,
            # the probe cannot be answered until the broker answers — a 5.0 s
            # probe timeout per admission, during which every stream this node
            # is relaying stops being read and its engine stops decoding
            # (node-g 2026-10-18; tests/test_yakgrid_llm_loop_blocking.py).
            # The caller's own wait budget is how long the broker may hold the
            # admission for room (an idle tenant evicted, a lease ended, a worker
            # done loading) before a refusal is final. Without it a card briefly
            # full answered 503 at once (xc-tower-ubuntu 2026-12-02). Bounded so
            # the HTTP call outlives the broker's wait.
            try:
                caller_wait = _wait_budget(parsed_body)
                admit_wait = min(caller_wait, max(0.0, ADMIT_TIMEOUT - 30.0))
            except ValueError:
                caller_wait = admit_wait = 0.0
            # ...but only for a need one of THIS node's units can meet: the host
            # broker places only them (another host's unit is reached by fleet
            # routing, before this point), so for any other need waiting can
            # never end in a grant. Waiting anyway turned the instant "nothing
            # satisfies" for require:class=llm,params_b=[100000,] into a
            # 120 s+ hang (zz-whitby 2026-12-02).
            if requirement is not None and not any(_local_satisfies(n, requirement) for n in SPECS):
                admit_wait = 0.0

            # Repeated grants, memory defers and engine admission share a
            # caller's explicit allowance. The first broker call may always
            # try immediate service, even when the wait budget is zero.
            asked_from = time.monotonic()
            retry_until = asked_from + admit_wait
            explicit_wait = isinstance(parsed_body, dict) and "yakgrid_max_wait_s" in parsed_body

            async def _pause(seconds, deadline):
                # A retry arriving exactly at the deadline cannot start a
                # fresh wait. Never sleep past the caller's remaining time.
                remaining = deadline - time.monotonic()
                if remaining <= 0 or seconds >= remaining:
                    return False
                await _while_connected(queue_reader, asyncio.sleep(max(0, seconds)), _nothing_held)
                return time.monotonic() < deadline

            first_attempt = True
            drain_started = None
            try:
                while True:
                    try:
                        wait_s = admit_wait if first_attempt else max(0.0, retry_until - time.monotonic())
                        first_attempt = False
                        res = await _admit_while_connected(
                            queue_reader, ask_kind, requires=ask_requires,
                            owner_id=asserted or f"yakgrid-llm:{HOST_ID}",
                            owner_asserted=bool(asserted), token=_FLEET_TOKEN, timeout=ADMIT_TIMEOUT,
                            queue_wait_s=wait_s)
                    except OSError:
                        if await _pause(2.0, retry_until):
                            continue
                        raise
                    if path == "chat/completions":
                        # A local transport cap can be shorter than the caller's
                        # allowance. It cannot prove that allowance expired.
                        _check_host_wait(res, positive_wait=explicit_wait and wait_s > 0,
                                         expired=time.monotonic() >= asked_from + caller_wait)
                    if not res.get("granted") and res.get("retry_after_s"):
                        if await _pause(min(float(res["retry_after_s"]), 30.0), retry_until):
                            continue
                    elif not res.get("granted") and "host memory" in str(res.get("defer_reason") or ""):
                        # Maintain the host's drain while task attempts finish.
                        # A caller that supplied no shorter limit retains the
                        # configured host drain window.
                        if drain_started is None:
                            drain_started = time.monotonic()
                            print(f"[yakgrid-llm] {requirement or unit}: waiting for host RAM "
                                  f"(draining task attempts): {res.get('defer_reason')}", flush=True)
                        drain_until = drain_started + DRAIN_WAIT_S
                        if explicit_wait:
                            drain_until = min(drain_until, retry_until)
                        if await _pause(DRAIN_POLL_S, drain_until):
                            continue
                    elif res.get("granted") and res.get("degraded") and not res.get("kind"):
                        if await _pause(NO_ROOM_POLL_S, retry_until):
                            continue
                    break
            finally:
                finished = time.monotonic()
                if drain_started is not None:
                    ctx["drain_ms"] = round((finished - drain_started) * 1000, 1)
                ctx["broker_wait_ms"] = (finished - asked_from) * 1000
            served = res.get("kind")
            # A GRANT THAT NAMES NO UNIT answers no requirement. It is the degrade
            # shape (`granted: True, device_id: None, degraded: <why>`: no broker
            # answered, or planning raised inside hostd). Read as "no kind", it
            # became `503 nothing satisfies {...}` with no reason and no log line
            # while flash_next cold-loaded (xc-tower-ubuntu 2026-12-02), and the
            # "arbitration unavailable" refusal below never ran. A unit that
            # satisfies the need and whose engine THIS node already started needs
            # no placement, so wait on it; otherwise refuse, naming the degrade.
            if requirement is not None and not served and res.get("granted"):
                why = res.get("degraded") or "the broker granted without naming a unit"
                started = next((n for n in _ordered(prefer)
                                if _local_satisfies(n, requirement) and n in _procs), None)
                if started is None:
                    print(f"[yakgrid-llm] admit(requires={requirement}) answered without a "
                          f"unit ({why}); refusing", flush=True)
                    # No unit here meets it at all: that is still "nothing
                    # satisfies", now with the degrade named beside it.
                    if not any(_local_satisfies(n, requirement) for n in SPECS):
                        raise HTTPException(
                            status_code=503,
                            detail=(f"nothing satisfies {requirement} — no unit on this node "
                                    f"meets it, and arbitration is unavailable ({why})"))
                    raise HTTPException(
                        status_code=503,
                        detail=f"cannot resolve {requirement}: arbitration unavailable ({why})")
                print(f"[yakgrid-llm] admit(requires={requirement}) answered without a unit "
                      f"({why}); serving {started}, already started on this node", flush=True)
                served = started
                res = {**res, "kind": started, "device_id": DEVICE_ID_SELF, "degraded": None}
            # A loading transition temporarily withholds this facade's fleet
            # registration. During that gap the broker can answer "nothing
            # satisfies" even though this process's static catalogue declares
            # the requested unit. Falling back only to a LOCAL exact match is
            # safe: the manager still enforces coload policy before loading, so
            # an exclusive single-GPU deployment evicts its other local unit.
            # This is not a placement guess for an arbitrary peer.
            # ONLY WHEN THE BROKER DID NOT KNOW THE UNIT. On 2026-09-30 the
            # broker answered "no device can fit even with preemption" (an
            # image model held the card), this fallback loaded the 27B anyway,
            # the start failed, the in-flight load withheld this node's
            # registration, the broker then answered "no unit satisfies", and
            # the fallback fired again: 346 doomed starts, llm_general down
            # 05:29-15:42. A refusal of a unit the broker KNOWS is final here.
            # ...and "no unit satisfies" for a requirement one of OUR units
            # meets is ALSO "did not know": the facade blocks while it serves,
            # so a load drops the registration and the broker's snapshot loses
            # this node entirely (measured 2026-10-02: a re-route to a
            # locally-known flash_next died as a 503 while the broker's world
            # held no tower-llm units at all). The local check below stays the
            # discriminator: when no local unit satisfies either, the refusal
            # is real and final.
            _stale = "no unit satisfies" in str(res.get("defer_reason") or "")
            if (requirement is not None and not served
                    and (_broker_did_not_know(res) or _stale)):
                local_declared = next((n for n in _ordered(prefer)
                                       if _local_satisfies(n, requirement)), None)
                if local_declared:
                    print(f"[yakgrid-llm] broker temporarily forgot {requirement}; "
                          f"using locally declared {local_declared}", flush=True)
                    served = local_declared
                    res = {**res, "kind": served, "granted": True,
                           "device_id": DEVICE_ID_SELF, "reason": None}
            # Log the planner's answer only when it did NOT grant. A refusal
            # for a requirement is otherwise invisible: the caller gets a 503
            # naming what it asked for, and nothing says what the planner
            # decided or why. That gap cost an afternoon.
            if requirement is not None and not res.get("granted"):
                print(f"[yakgrid-llm] admit(requires={requirement}) refused -> "
                      f"kind={res.get('kind')!r} reason={res.get('reason')!r}", flush=True)
            if requirement is not None:
                if not served:
                    # ...so the planner's OWN words ride the refusal: "no unit
                    # satisfies {...}" and "residency floor: llm_general loaded
                    # 37s ago is protected for 60s" are different answers and
                    # cost different actions (change the request vs wait).
                    why = str(res.get("defer_reason") or res.get("reason")
                              or "the broker refused without a reason")
                    raise HTTPException(
                        status_code=503,
                        detail=f"nothing satisfies {requirement} — {why}")
                # WHICH unit a requirement resolved to, every time it changes
                # the answer. Only refusals were logged, so a grant that chose
                # a different model than the caller had in mind left no trace
                # at all — the whole reason it took a response body's `model`
                # field to notice a 27B request being served by a 9B.
                if served != unit:
                    print(f"[yakgrid-llm] {requirement} -> {served}"
                          + (f" (request named {unit})" if unit else ""), flush=True)
                unit = served
            granted, degraded = res.get("device_id"), res.get("degraded")
            # A broker that ANSWERED and did not grant has refused. Loading
            # anyway is what admission exists to stop: it puts a model on a card
            # the planner never cleared, which is an OOM at best and someone
            # else's evicted model at worst.
            if not degraded and not res.get("granted"):
                refused = res.get("reason") or "the planner did not grant a device"
                # The planner's own why, and how long the drain was waited out
                # — "no room" alone cannot tell a caller it queued behind batch.
                if res.get("defer_reason"):
                    refused += f" ({res['defer_reason']})"
                if ctx.get("drain_ms") is not None:
                    refused += (f"; waited {ctx['drain_ms'] / 1000:.0f} s for task "
                                f"attempts to drain (YAKGRID_LLM_DRAIN_WAIT_S)")
        except _CallerGone as e:
            ctx["queue_ms"] = ctx["broker_wait_ms"]
            raise HTTPException(status_code=499, detail="the caller went away during placement") from e
        except HTTPException:
            raise                             # a refusal we raised ourselves, not a fault
        except Exception as e:                # unreachable: arbitration is not the model
            degraded = f"{type(e).__name__}: {e}"
    if degraded and requirement is not None:
        # Degrading means "proceed without arbitration", and there is no such
        # thing for a REQUIREMENT: which model satisfies it is precisely what we
        # could not ask. Serving whatever this node happens to hold would answer
        # a different question than the caller asked.
        raise HTTPException(
            status_code=503,
            detail=f"cannot resolve {requirement}: arbitration unavailable ({degraded})")
    if degraded:
        print(f"[yakgrid-llm] admission unavailable for {unit} "
              f"({degraded}) — loading without it", flush=True)
    if refused:
        raise HTTPException(status_code=503,
                            detail=f"{unit} was not admitted: {refused}")

    elsewhere = fleet_target or held_peer
    if granted and DEVICE_ID_SELF and granted != DEVICE_ID_SELF:
        elsewhere = _peer_at(granted)
        if elsewhere is None:
            raise HTTPException(
                status_code=503,
                detail=f"{unit} was placed on {granted}, which is not this node "
                       f"and has no reachable peer")
    # USE THE COPY THAT EXISTS. The planner was asked "where may I put this?"
    # and answers with a card that is free — for a node whose own card is empty,
    # that is its own card, every time. It is a correct answer to the wrong
    # question: a unit already resident (or loading) on a peer of our kind needs
    # no placement at all, and loading a second copy wastes a whole card to
    # serve what the host already serves. Observed as two 21.7 GB copies of one
    # 27B across two 3090s, leaving nowhere to put a 3 GB embedding unit.
    #
    # After the `granted` branch, so an explicit placement still wins; before
    # `manager.ensure`, which is the load this avoids. `already_here` short-
    # circuits it, so a node serving the unit itself never pays for this.
    if not elsewhere and not already_here:
        holder = await _off_loop(lambda: _held_on_host(unit))
        if holder:
            ctx["shortcut"] = "same-host peer"
            print(f"[yakgrid-llm] {unit} is held by {holder} — forwarding "
                  f"rather than loading a second copy", flush=True)
            elsewhere = holder

    foreign = not elsewhere and not already_here and _foreign_listener(unit)
    if foreign:
        print(f"[yakgrid-llm] {unit}: port {SPECS[unit]['port']} is served by a vLLM this "
              f"node did not start -- forwarding to it rather than loading, which would "
              f"evict this node's residents. Two nodes share this port: give each its own "
              f"YAKGRID_LLM_PORT_OFFSET.", flush=True)

    ctx["unit"] = unit
    ctx["requirement_hash"] = requirement_hash(requirement)
    ctx["forwarded"] = bool(elsewhere or foreign)
    if prefer:
        _k, ctx["preference_receipt"] = _prefer_key(unit, prefer)
    # PER-UNIT ADMISSION QUEUE (design §4a): the engine admits `max_concurrent`
    # requests; the rest wait by `yakgrid_urgency` (bound 64), and the overflow is a 429 naming
    # the queue state — never an unbounded pile-up inside a saturated engine.
    # `queue_ms` (how long this one waited) goes on the demand record.
    # OFF THE EVENT LOOP: `acquire` BLOCKS while the engine is at its limit
    # (that is the queue), and a blocking wait inside an async handler wedges
    # the whole node — every other request, including /livestack/residence,
    # stops answering (measured 2026-10-02: residence:000 with the engine
    # idle). The wait is real; it just must not hold the loop.
    import asyncio as _asyncio
    # A request the FLEET placed elsewhere is that node's to queue: holding a
    # place in a local unit's queue for it would make this node's own unit
    # look busy (and one slot tighter) while serving nothing.
    # A request this unit's ENGINE cannot take without dying (llama.cpp's
    # tokenizer on a long unbroken run) is refused here, before it costs a queue
    # place, and before it can crash the engine under every other caller
    # (zz-whitby 2026-12-02: one ~50 KB test prompt segfaulted inkling_mini and
    # 502'd every request in flight).
    if not elsewhere and not fleet_target and unit in SPECS and isinstance(parsed_body, dict):
        _why = _engine_for(SPECS[unit]).request_refusal(SPECS[unit], path, parsed_body)
        if _why:
            print(f"[yakgrid-llm] refused for {unit}: {_why[:160]}", flush=True)
            raise HTTPException(status_code=400, detail=_why)
    if not fleet_target and not warm_only:
        _slot = await _queue_admit(unit, parsed_body, ctx, queue_reader)
        # How many requests this unit is running, this one included: a batched
        # engine decodes each stream slower, and the speed evidence must say which.
        try:
            ctx["in_flight"] = int(_QUEUES.status(unit, _max_concurrent(unit))["in_flight"])
        except Exception:
            ctx["in_flight"] = None
    if elsewhere:
        _busy.acquire()
        url = f"{elsewhere}/v1/{path}"
    elif foreign:
        _busy.acquire()
        url = f"{_base_of(unit)}/v1/{path}"
    else:
        try:
            # OFF THE LOOP. `manager.ensure` blocks for the whole engine start
            # (minutes) and for the retry back-off after a failed one. Called
            # inline it froze the event loop: the listen queue filled to
            # 2049/2048, /health timed out for ~30 min and the service had to be
            # SIGKILLed (node-a 2026-10-21, llm_general failing to start
            # on a full card). A dedicated pool keeps those waits from also
            # starving the default executor the broker calls use.
            def handoff():
                if warm_only:
                    return _ensure_on_gpu(unit, ctx["evictions_seen"], warm_stamp=ready[unit])
                return _ensure_on_gpu(unit, ctx.get("evictions_seen"))

            await asyncio.get_running_loop().run_in_executor(_ENSURE_POOL, handoff)
        except _NoRoom as e:
            if warm_only:
                # No inference. Return the slot without crediting served work.
                await _discard_slot(ctx.pop("queue_slot"))
                return _stale_response(ctx, "not_resident")
            # The card filled between the grant and the start (the broker gave it
            # to another tenant). Ask for room again, within the caller's budget,
            # rather than start into it or give up at once.
            try:
                remaining_body = parsed_body
                if isinstance(parsed_body, dict) and "yakgrid_max_wait_s" in parsed_body:
                    remaining_body = {**parsed_body, "yakgrid_max_wait_s":
                                      max(0.0, _wait_budget(parsed_body) - ctx.get("queue_ms", 0.0) / 1000)}
                room_from = time.monotonic()
                try:
                    await _await_room(unit, remaining_body, str(e), queue_reader)
                finally:
                    ctx["queue_ms"] = ctx.get("queue_ms", 0.0) + (time.monotonic() - room_from) * 1000
            except _CallerGone as e2:
                raise HTTPException(status_code=499, detail="the caller went away seeking room") from e2
            except Exception as e2:
                _release_slot(ctx)
                raise HTTPException(status_code=503, detail=f"{unit} unavailable: {e2}")
        except Exception as e:
            _release_slot(ctx)
            raise HTTPException(status_code=503, detail=f"{unit} unavailable: {e}")
        url = f"{_base_of(unit)}/v1/{path}"

    # NORMALIZE before forwarding. Resolving a unit is not the same as ASKING it
    # for what the requirement implied, and the gap between those two is a
    # silent failure: `model: "require:..."` reaches a backend whose served
    # names do not include it, and a requirement that selected a
    # thinking-capable unit never actually turns thinking ON.
    # A fleet-routed request travels AS ASKED: the receiving node resolves the
    # requirement against its own units. Normalising it here rewrote `model`
    # to THIS node's unit, and the receiver was asked for a unit by name
    # (node-g -> tower 2026-10-18: a 27B request arrived as `flash_next`).
    # A same-host peer forward is the same: the peer is a facade with its own
    # unit table, so it gets the requirement, not this node's idea of it.
    if (not elsewhere and isinstance(parsed_body, dict)
            and (requirement is not None or "yakgrid_requires" in parsed_body)):
        out = dict(parsed_body)
        out.pop("yakgrid_max_wait_s", None)
        out.pop("yakgrid_requires", None)          # ours, not the backend's
        out.pop("yakgrid_regions", None)           # policy for the router, not the engine
        served = SPECS.get(unit, {}).get("model") or unit
        if str(out.get("model", "")).startswith("require:") or requirement is not None:
            out["model"] = served
        # vLLM selects a LoRA by serving it under the adapter's own name. A
        # requirement that asked for an adapter and was then sent to the base
        # model's name would get the base weights and a 200 -- the exact silent
        # substitution this normalisation exists to prevent.
        wanted = [k[len("adapter."):] for k in (requirement or {}) if k.startswith("adapter.")]
        if len(wanted) > 1:
            # This runs AFTER the in-flight places were taken; a refusal that
            # holds them would make the node look busy (and its queue one slot
            # tighter) for a request that has already ended.
            _busy.release()
            _release_slot(ctx)
            raise HTTPException(status_code=400,
                                detail=f"yakgrid: one request can use one adapter, asked for {wanted}")
        if wanted:
            out["model"] = wanted[0]
            ctx["adapter"] = wanted[0]
        # The parameter the requirement implied. Asking for `thinking` and then
        # not sending `enable_thinking` gets a capable unit that does not think.
        if requirement.get("thinking") is True if requirement else False:
            kw = dict(out.get("chat_template_kwargs") or {})
            kw.setdefault("enable_thinking", True)
            out["chat_template_kwargs"] = kw
        body = json.dumps(out).encode()

    # Named/local requests also carry the queue contract; engines do not.
    if not elsewhere and not fleet_target and isinstance(parsed_body, dict) \
            and any(k in parsed_body for k in ("yakgrid_max_wait_s", _URGENCY_FIELD, _prefix.FIELD)):
        engine_body = json.loads(body)
        engine_body.pop("yakgrid_max_wait_s", None)
        engine_body.pop(_URGENCY_FIELD, None)
        engine_body.pop(_prefix.FIELD, None)
        body = json.dumps(engine_body).encode()
    if not elsewhere and not fleet_target:
        body = _bound_output(path, parsed_body, body)
    # The caller's dialect is vLLM's; this unit's engine translates what it must
    # (llama.cpp: structured_outputs.choice -> a wider top_logprobs). Only for our
    # own engine: a peer or fleet target translates for its own.
    if not elsewhere and not fleet_target and unit in SPECS:
        # The model's own spelling of the request first (its template's thinking
        # switch), then the engine's.
        body = _model_dialect(SPECS[unit], path, body)
        body = _engine_for(SPECS[unit]).prepare_request(SPECS[unit], path, body)

    headers = {k: v for k, v in request.headers.items()
               if k.lower() not in {"host", "content-length", _SLOT_RECEIPT}}
    headers["x-request-id"] = ctx["request_id"]
    timeout = httpx.Timeout(_wait_budget(parsed_body) + float(os.environ.get("YAKGRID_LLM_PROXY_TIMEOUT", "300")))
    if fleet_target and named_route is not None and isinstance(parsed_body, dict) \
            and str(parsed_body.get("model") or "").strip() == "local":
        # `local` means "the receiving node's default", which on another node may
        # be another model. The target was ranked for hosting `named_route`, so
        # ask it for that unit by name. Any other name travels as asked.
        routed_body = json.loads(body)
        routed_body["model"] = named_route
        body = json.dumps(routed_body).encode()
    if fleet_target:
        # PLACED by the fleet: send marked routed (the receiver never re-routes),
        # with what we expect of it. One retry on a refusal that cost the caller
        # no byte (fleet_route.send_routed); never after streaming starts.
        attempts: list = []
        ctx["fleet_route"]["attempts"] = attempts

        ctx["sent_at"] = time.time()
        # A need no unit HERE meets has nowhere else to go: if every target
        # refused before a byte reached the caller (a node restarting refuses
        # connections, or answers not-resident), route again from a fresh view
        # within the caller's budget rather than fail it (zz-whitby 2026-12-02:
        # route_failed 502 in 3.5 s while flash_next's node restarted).
        try:
            retry_budget = (min(_wait_budget(parsed_body), max(0.0, ADMIT_TIMEOUT - 30.0))
                            if requirement is not None
                            and not any(_local_satisfies(n, requirement) for n in SPECS) else 0.0)
        except ValueError:
            retry_budget = 0.0
        route_from = time.monotonic()
        # Re-reading a remembered view cannot restore time spent at a receiver.
        wait = (_wait_budget(parsed_body) if path in ("chat/completions", "completions")
                and isinstance(parsed_body, dict) and "yakgrid_max_wait_s" in parsed_body else 0.0)
        wait_until = route_from + wait if wait else None
        # This facade owns the upstream pool for one forwarded call. Stop
        # its retries too if the reader leaves between attempts.
        client = httpx.AsyncClient(timeout=timeout)

        async def forward(target, expect, live):
            def rechoose(tried):
                tgt, rec = _fleet_choose(live, route_require, prefer, SELF_BASE,
                                         expected_tokens=_expected_tokens(parsed_body),
                                         regions=regions, exclude=tried, **route_kind)
                return tgt, (rec.get("expect") or "cold")

            while True:
                try:
                    return await _send_routed(
                        first=(target, expect), rechoose=rechoose,
                        router_id=HOST_ID, request_id=ctx["request_id"],
                        method=request.method, path=path, body=body, headers=headers,
                        params=dict(request.query_params), timeout=timeout, attempts=attempts,
                        on_stale=lambda t: _mark_cold(FLEET_URL, t), client=client,
                        wait_until=wait_until)
                except _RouteFailed as e:
                    if time.monotonic() - route_from + FLEET_REMEMBERED_POLL_S >= retry_budget:
                        raise HTTPException(status_code=e.status,
                                            detail={"error": "route_failed", "attempts": e.attempts})
                    await asyncio.sleep(FLEET_REMEMBERED_POLL_S)
                    polled = await _off_loop(lambda: _view_with_self(_fleet_view(FLEET_URL)))
                    if wait_until is not None and time.monotonic() >= wait_until:
                        raise HTTPException(status_code=e.status,
                                            detail={"error": "route_failed", "attempts": e.attempts})
                    latest = polled if polled is not None else live
                    tgt, _ = _fleet_choose(latest, route_require, prefer, SELF_BASE,
                                           expected_tokens=_expected_tokens(parsed_body),
                                           regions=regions, **route_kind)
                    if tgt:
                        # A restarted node may no longer hold its resident unit.
                        target, expect, live = tgt, "cold", latest

        try:
            resp, _ = await _while_connected(
                queue_reader, forward(fleet_target, fleet_expect, view), _discard_routed)
        except BaseException as e:
            _busy.release()
            _release_slot(ctx)
            await client.aclose()
            if isinstance(e, _CallerGone):
                raise HTTPException(status_code=499, detail="the caller went away during forwarding") from e
            raise
    else:
        client = httpx.AsyncClient(timeout=timeout)
        try:
            req = client.build_request(request.method, url, content=body, headers=headers,
                                       params=dict(request.query_params))
            if await _caller_gone(request):
                raise _CallerGone()
            if prefix_mark is not None and not elsewhere:
                await _prime_prefix(client, unit, path, body, prefix_mark, headers, ctx)
                if await _caller_gone(request):
                    raise _CallerGone()
            ctx["sent_at"] = time.time()          # first-token time starts here, not at the queue
            resp = await _send_while_caller_waits(client, req, request)
        except asyncio.CancelledError:
            # Parent cancellation is not translated to a reader refusal.
            # The active request has stopped, so return all capacity.
            _busy.release()
            _release_slot(ctx)
            await client.aclose()
            raise
        except _CallerGone:
            _busy.release()
            _release_slot(ctx)
            await client.aclose()
            print(f"[yakgrid-llm] {ctx.get('request_id')}: the caller went away; not served", flush=True)
            raise HTTPException(status_code=499, detail="the caller went away")
        except Exception as e:
            await client.aclose()
            _busy.release()
            _release_slot(ctx)
            # The TYPE is part of the answer: `Server disconnected without sending
            # a response` and `All connection attempts failed` are different
            # failures, and an empty message carried neither (this is how the
            # acceptance's first 502 said nothing at all).
            raise HTTPException(status_code=502,
                                detail=f"proxy to {unit} failed: "
                                       f"{type(e).__name__}: {e or '(no message)'}")

    # A CONTEXT REFUSAL IS A ROUTING FACT, NOT A VENDOR STRING.
    #
    # vLLM answers an over-long prompt with a 400 whose text names the numbers
    # exactly: "maximum context length is 16384 tokens ... your prompt contains
    # at least 16385 input tokens". Streamed straight through, that arrived in a
    # user-visible chat bubble as a raw upstream error, and diagnosing it by
    # hand on 2026-09-08 took reading vLLM logs to discover the Overlord's
    # prompt (system text plus ~46 tool schemas) had outgrown the unit's window
    # by ONE token.
    #
    # YakGrid cannot derive this need up front — token counts depend on the
    # candidate model's tokenizer and template, which is why
    # docs/livestack-yakgrid.md refuses to gate on a body-size estimate. But it
    # does not have to estimate: the unit MEASURED it and said so. So the answer
    # is restated in YakGrid's own terms, naming the need and whether anything
    # on this node could serve it — the difference between "the vendor said no"
    # and "you asked for more context than this node has".
    if resp.status_code == 400:
        try:
            raw = await resp.aread()
        finally:
            await resp.aclose()
            await client.aclose()
            _busy.release()
            _release_slot(ctx)
        text = raw.decode("utf-8", "replace")
        # WHETHER this refusal means "the prompt is too long" is the ENGINE's
        # dialect, not a string this server knows: vLLM says "maximum context
        # length is 16384 tokens ... at least 16385 input tokens", llama.cpp
        # says "prompt (144950 tokens) + max tokens (16) exceeds the context
        # (131072)". The adapter answers `context_refusal` — the seam that
        # exists for exactly this (measured 2026-10-02: the block matched only
        # vLLM's words and a llama.cpp refusal fell through to a raw passthrough,
        # never the 413 with the need named).
        _ctx_refusal = (_engine_for(SPECS.get(unit) or {})
                        .context_refusal(400, raw)) if unit in SPECS else None
        if not _ctx_refusal:
            _t = UsageTail()
            _t.feed(raw)
            _note_demand(ctx, "refused", 400, _t)
        if _ctx_refusal:
            needed = None
            m = re.search(r"at least (\d+) input tokens", text)
            if not m:
                m = re.search(r"prompt \((\d+) tokens\)", text)
            if m:
                # +1: a prompt of exactly N tokens needs room for N, and the
                # message reports a floor ("at least"), never a ceiling.
                needed = int(m.group(1))
            widest, widest_name = 0, None
            for name in SPECS:
                served = _attributes_for(SPECS[name]).get("context_len") or 0
                if int(served) > widest:
                    widest, widest_name = int(served), name
            # The window must hold the prompt AND the reserved output, so the
            # need is input + max_tokens. The first version of this message
            # compared `needed` against the widest window alone, decided a wider
            # unit "exists", and named the very unit that had just refused —
            # because 24561 input fits 24576 and 24561 + 16 does not.
            reserve = 0
            if isinstance(parsed_body, dict):
                try:
                    reserve = int(parsed_body.get("max_tokens") or 0)
                except (TypeError, ValueError):
                    reserve = 0
            total = None if needed is None else needed + reserve
            # A RE-ROUTE, ONCE (design §4c): when ANOTHER unit can hold the
            # need, state the need as a REQUIREMENT and re-run admission — the
            # only loop-safe way to re-route. Never pick a unit by name (the
            # planner chooses, and may move the model), and never loop: one
            # re-route per request, and the next context refusal is answered as
            # it comes. When nothing else can hold it, the 413 below stands.
            # ONLY FOR AN UN-NAMED REQUEST (task 3.5): a caller that NAMED a
            # unit chose it and gets the 413 — a silent re-route to some other
            # model they did not ask for is exactly what "named is named"
            # forbids. `requirement` is set exactly when the caller stated a
            # NEED (or named nothing, where the path implies the class).
            if requirement is not None and isinstance(parsed_body, dict) \
                    and total is not None and not ctx.get("context_rerouted"):
                # The need ANDed into the caller's OWN clauses (a unit that can
                # hold the prompt but not the adapter is no answer), and only
                # making the query STRICTER.
                want = {**(requirement or {}), "context_len>=": total}
                if any(n != unit and _local_satisfies(n, want) for n in SPECS):
                    ctx["context_rerouted"] = True
                    print(f"[yakgrid-llm] context refusal on {unit} ({total} tokens) "
                          f"— re-routing once to require:class=llm,context_len>={total}",
                          flush=True)
                    rerouted = dict(parsed_body)
                    rerouted.pop("yakgrid_requires", None)
                    rerouted["yakgrid_requires"] = want
                    return await _proxy_impl(
                        path, _Retargeted(request, json.dumps(rerouted).encode()), ctx)
            served_here = int(_attributes_for(SPECS[unit]).get("context_len") or 0) if unit in SPECS else 0
            wider = widest > served_here
            if total is None:
                detail = f"{unit} refused this request's context length: {text.strip()[:200]}"
            elif not wider:
                detail = (f"this request needs {total} tokens ({needed} input + {reserve} reserved "
                          f"for output); the widest unit on this node is {unit} at {served_here}. "
                          f"Nothing here can satisfy it — raise that unit's max_model_len (bounded "
                          f"by its KV cache) or send less.")
            else:
                detail = (f"this request needs {total} tokens ({needed} input + {reserve} reserved "
                          f"for output) and was served by {unit} at {served_here}. {widest_name} "
                          f"serves {widest} — state the need, e.g. "
                          f"require:class=llm,context_len>={total}.")
            print(f"[yakgrid-llm] context refusal on {unit}: needed={needed} widest={widest}",
                  flush=True)
            raise HTTPException(status_code=413, detail=detail)
        # Any other 400 is the caller's own and passes through unchanged.
        async def replay_400():
            yield raw
        return StreamingResponse(
            replay_400(), status_code=400,
            headers={k: v for k, v in resp.headers.items()
                     if k.lower() not in {"content-length", "transfer-encoding", "connection", "keep-alive"}},
        )

    # Stamp each streamed chunk with when this node got it from its ENGINE
    # (`yakgrid.t_ms`, see SseStamper). Only when the upstream IS the engine: a
    # node relaying another YakGrid node (fleet-placed, or a same-kind peer that
    # holds the unit) passes the serving node's stamp through, which is the one
    # taken nearest the engine.
    stamper = None
    if not fleet_target and not elsewhere and resp.status_code < 400 \
            and path.strip("/") == "chat/completions" \
            and isinstance(parsed_body, dict) and parsed_body.get("stream") \
            and not resp.headers.get("content-encoding"):
        stamper = SseStamper(ctx.get("t0_mono") or time.monotonic())

    async def body_iter():
        # The request is in flight until the LAST byte has been streamed to the
        # caller, not until the upstream accepted it — a generation that is still
        # producing tokens is still occupying the card.
        tail = UsageTail()
        # The upstream status only describes the headers. These accounting
        # outcomes cannot change the status already sent to the caller.
        result = ("transport", 502, None)
        try:
            async for chunk in resp.aiter_raw():
                tail.feed(chunk)
                if stamper is None:
                    yield chunk
                    continue
                out = stamper.feed(chunk)
                if out:
                    yield out
            if stamper is not None:
                out = stamper.flush()
                if out:
                    yield out
            # Only a complete, local reply can teach the queue. This point is
            # never reached if the stream was cut or its reader went away.
            slot, price = ctx.get("queue_slot"), ctx.get("service_price")
            if (slot is not None and price and price["source"] == "decode_bound" and
                    resp.status_code == 200 and not fleet_target and not elsewhere):
                slot.observe_local_success()
            if (slot is not None and price and price["limit"] is not None and
                    resp.status_code == 200 and not fleet_target and not elsewhere):
                revision = ctx.get("generation_revision")
                usage = tail.completed_chat_tokens() if revision else None
                ctx["bounded_generation_sample"] = _SERVICE_HISTORY.observe(
                    ctx["unit"], price, time.monotonic() - slot.started,
                    receipt=request.headers.get(_SLOT_RECEIPT) if ctx.get("routed_by") else None,
                    warm_bounded_tokens=usage, revision=revision)
            result = ("ok" if resp.status_code < 400 else "refused", resp.status_code, tail)
        except (asyncio.CancelledError, GeneratorExit):
            result = ("abandoned", 499, None)
            raise
        finally:
            try:
                try:
                    await resp.aclose()
                finally:
                    await client.aclose()
            finally:
                _busy.release()
                _release_slot(ctx)
                _note_demand(ctx, *result)

    out_headers = {k: v for k, v in resp.headers.items()
                   if k.lower() not in {"content-length", "transfer-encoding", "connection", "keep-alive",
                                        SERVED_BY_HEADER}}
    host = _served_by(HOST_ID, bool(elsewhere), resp.headers.get(SERVED_BY_HEADER),
                      attempts if fleet_target else [], view)
    if host:
        out_headers[SERVED_BY_HEADER] = host
    if ctx.get("queue_ms") is not None:
        out_headers[QUEUE_WAIT_HEADER] = str(round(ctx["queue_ms"]))
    return StreamingResponse(body_iter(), status_code=resp.status_code, headers=out_headers)


STOP_IDLE_S = 5.0

# The worker starts its idle clock on write, before the router starts
# its three-second clock on receipt. Allow for both legs of a relayed
# request. Observed transit bounds were 2.573 s back and 45.075 s out,
# so the next headers can arrive after 51 s. This only bounds idle HTTP
# reuse. Admission, requests in progress and STOP_IDLE_S stay independent.
HTTP_KEEP_ALIVE_S = 60


def _server(port: int):
    """The HTTP server, whose stop waits for requests and not for connections.

    A stop lets a running generation finish (TimeoutStopSec=600). But uvicorn waits for every
    open CONNECTION too, so a client that never closes one held a node with nothing in flight
    for the full ten minutes, refusing new work, until systemd killed it (zz-whitby
    2026-12-10; the router had the same, c30c28a4). Once no request has been in flight for
    STOP_IDLE_S, what is still open is dropped and the normal shutdown goes on."""
    import uvicorn

    class _Server(uvicorn.Server):
        def handle_exit(self, sig, frame):
            _SHUTDOWN.set()
            threading.Thread(target=self._drop_idle, name="stop-idle", daemon=True).start()
            super().handle_exit(sig, frame)

        async def startup(self, *a, **k):
            self._loop = asyncio.get_running_loop()
            await super().startup(*a, **k)

        def _drop_idle(self):
            quiet_from = time.monotonic()
            while time.monotonic() - quiet_from < STOP_IDLE_S:
                time.sleep(0.2)
                if _busy():
                    quiet_from = time.monotonic()

            def drop():
                left = [c for c in list(self.server_state.connections) if getattr(c, "transport", None)]
                if left or self.server_state.tasks:
                    print(f"[yakgrid-llm] stopping: no request in flight for {STOP_IDLE_S:.0f}s, "
                          f"dropping {len(left)} open connection(s)", flush=True)
                for c in left:
                    c.transport.abort()
                for t in list(self.server_state.tasks):
                    t.cancel()
            try:
                self._loop.call_soon_threadsafe(drop)
            except RuntimeError:
                pass                        # the loop already closed: the stop is done

    return _Server(uvicorn.Config(app, host="0.0.0.0", port=port,
                                  timeout_keep_alive=HTTP_KEEP_ALIVE_S))


if __name__ == "__main__":
    # Without a handler SIGHUP would terminate the process.
    signal.signal(signal.SIGHUP, lambda *_: _reload_classifier_principals())
    _server(NODE_PORT).run()
