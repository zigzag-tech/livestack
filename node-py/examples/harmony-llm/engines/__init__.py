"""The engine seam of harmony-llm.

ONE question per engine: what do I launch (``argv``/``env``), is it up
(``ready``), what did it cost (``measure``), what does its launch line MEAN
(``launch_attributes``), how do I stop it (``stop``), and does this refusal
mean "the prompt is too long" (``context_refusal``). Everything else in this
server — routing, admission, the queue, forwarding — is engine-blind on
purpose: today's two engines are vLLM (a subprocess that owns a slice of a
card) and Strata (a llama.cpp-lineage C++/CUDA engine whose weights live in
host RAM and whose cache sizes itself to the free VRAM), and the day the
second one arrived with its own adapter is the day the seam paid for itself.

An engine is NEVER a requestable attribute: a caller states what it needs
(``class=llm,context_len=[131072,]``) and Harmony picks who serves it.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
from typing import Callable, Mapping, Optional, Protocol


def terminate_and_wait(proc, label: str) -> None:
    """Stop an engine process and WAIT for it to die.

    Returning while the process is still exiting reports VRAM freed that the
    driver has not reclaimed yet, and the planner would then grant against
    memory that is still held. SIGTERM first (an engine flushes and exits
    cleanly), then SIGKILL for one that ignores it."""
    if proc is None or proc.poll() is not None:
        return
    print(f"[harmony-llm] stopping {label}", flush=True)
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:
        proc.terminate()
    try:
        proc.wait(timeout=60)
    except subprocess.TimeoutExpired:
        print(f"[harmony-llm] {label} ignored SIGTERM; killing", flush=True)
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            proc.kill()
        proc.wait(timeout=30)


class LineCapture:
    """Engine-agnostic log capture: every line in, engines dig what they need.

    A vLLM puts its memory report on stdout during startup; a Strata does not
    report at all (its estimate comes from the GGUF). The tee thread speaks
    only this interface, so a new engine brings its own digger and nothing
    else changes. Unbounded by design — the ENGINE bounds what it keeps
    (``vllm_startup.StartupCapture`` keeps a few lines); a raw-line buffer of a
    server's whole stdout would be the unbounded log this codebase keeps
    refusing to be.
    """

    def __init__(self) -> None:
        self.lines: "list[str]" = []

    def feed(self, line: str) -> None:
        self.lines.append(line)


class NoRoom(RuntimeError):
    """The card this engine would start on MEASURES less free memory than the unit
    needs, so a start could only fail (and claim the card while failing). Raised
    before anything is launched; the caller asks the broker for room again
    instead (xc-tower-ubuntu 2026-12-02: Strata started into 2.4 GiB free a
    second after the broker evicted it for a TTS unit, failed after 70 s, and
    the doomed claim evicted the TTS unit too)."""


class Engine:
    """What harmony-llm must know to run one unit's engine. Nothing more.

    The exact shape follows this server's needs; the CONTENT is fixed by
    `openspec/changes/harmony-offload-engine-units` design §2: the engine owns
    argv/env/ready-measure/stop and the attributes it can derive from its own
    launch line, and the server keeps routing, admission and the queue.
    """
    #: The name a units file selects it by ("vllm", "strata").
    name: str = ""
    #: A cached prompt is reusable only from a checkpoint near its end, so a shared
    #: prefix must be read once on its own (prefix_prime.py). vLLM reuses by block.
    primes_prefix: bool = False

    def check_placement(self, spec: dict, expected: str, device: Optional[str]) -> None:
        """Engine-specific preconditions for a new process, before spawning."""

    def check_measurement(self, spec: dict, row: dict) -> None:
        """Reject a process that did not honor a required placement."""

    def capture(self) -> LineCapture:
        """A fresh startup-line capture for one launch."""
        return LineCapture()

    def argv(self, spec: dict, budget: "Mapping[str, float] | None" = None,
             total_bytes: Optional[float] = None) -> "list[str]":
        """The full launch line, program first. ``budget`` is the planner's
        grant (``{"vram_bytes": ...}``); an engine that sizes itself takes it,
        one that does not ignores it. ``total_bytes`` (VRAM of the card, when
        the caller measured it) is offered so a test never needs a GPU."""
        raise NotImplementedError

    def env(self, spec: dict, base_env: Mapping[str, str]) -> dict:
        """The child's environment. The default passes the parent through
        untouched (the trap at server.py's CUDA_VISIBLE_DEVICES comment is
        about setting it ONLY for the child — engines that need a device get it
        from the unit spec's process-wide setting, not from here)."""
        return dict(base_env)

    def ready(self, spec: dict, timeout: float = 2.0) -> bool:
        """Is the engine actually answering on this unit's port?"""
        raise NotImplementedError

    def measure(self, spec: dict, capture, pid: "int | None",
                argv: "list[str]") -> Optional[dict]:
        """The unit's measured cost, in the unit-measured-cost shape
        (``{"measured": "strata-startup"|"vllm-startup"|"unknown",
        "footprint": ..., "min_footprint": ..., "unmatched": [...]}``), or None
        when this engine reports nothing (and the declared prior stands).

        May block briefly for its own log lines — the tee thread races the
        readiness poll. Never returns 0 and never silently returns the
        declared prior: "unknown" is an answer, silence is not."""
        raise NotImplementedError

    def launch_attributes(self, spec: dict) -> dict:
        """The unit's FULL attribute map (declared + what the launch line
        proves). An attribute that lies is worse than one that is missing, so
        launch-line facts always beat the config file."""
        raise NotImplementedError

    def stop(self, proc) -> None:
        """Stop the engine's process and WAIT for it to die. Returning while it
        is still exiting reports VRAM freed that the driver has not reclaimed."""
        raise NotImplementedError

    def adapters(self, spec: dict) -> "dict[str, tuple[str, int]]":
        """LoRA adapters this launch serves: name -> (path, rank). {} for
        engines without adapters."""
        return {}

    def adapter_launch_args(self, spec: dict) -> "list[str]":
        """The launch flags that make the adapters above served — [] for an
        engine that serves none (or serves them without flags)."""
        return []

    def prepare_request(self, spec: dict, path: str, body: bytes) -> bytes:
        """The request body as THIS engine must receive it (``path`` is the
        OpenAI route after ``/v1/``, e.g. ``chat/completions``). Callers speak
        one dialect, vLLM's; an engine that spells a field differently, or
        lacks one, translates here. The default sends the body unchanged."""
        return body

    def request_refusal(self, spec: dict, path: str, body) -> Optional[str]:
        """A request THIS engine cannot take without failing as a whole (not a
        caller error it would answer itself): the reason, answered 400 before the
        engine sees it, or None. ``body`` is the parsed JSON request. The default
        refuses nothing."""
        return None

    def context_refusal(self, status: int, body: bytes) -> Optional[str]:
        """Does this refusal mean "the prompt is too long"? Returns the
        vendor's text when it does (the router turns it into a routing fact);
        the default says no, so any other 400 passes through untouched."""
        return None

    def rev(self, spec: dict) -> str:
        """The engine revision this unit is PINNED to, for the ledger record:
        the operator's ``engine_rev``, else the engine's own version file, else
        "" (unknown — never a guess)."""
        declared = str(spec.get("engine_rev") or "").strip()
        return declared or self._version_file(spec)

    def _version_file(self, spec: dict) -> str:
        return ""


# Request fields that only SHORTEN a model's reasoning. A unit whose way of turning
# thinking off is one of these cannot turn it off: it still reasons, and a small
# max_tokens is spent on reasoning_content (Inkling-2-Mini, `content` empty at
# max_tokens 40 with enable_thinking false, zz-whitby 2026-12-02).
THINKING_BUDGET_FIELDS = frozenset({"thinking_budget_tokens", "reasoning_budget",
                                    "reasoning_budget_tokens"})


def can_think_off(spec: Mapping, attrs: Mapping) -> bool:
    """Can this unit answer WITHOUT reasoning when a request says
    `enable_thinking: false`? A unit that does not think can; a thinking unit can
    unless its declared `thinking_off` only budgets the reasoning. Derived, never
    declared: it is the capability a request's `enable_thinking: false` implies
    (request_language.derived_requirements), as `thinking` is for `true`."""
    if not attrs.get("thinking"):
        return True
    off = spec.get("thinking_off")
    return not (isinstance(off, Mapping) and THINKING_BUDGET_FIELDS & set(off))


def model_dialect(spec: Mapping, path: str, body: bytes) -> bytes:
    """The request as THIS MODEL must receive it, whatever the engine. Callers
    say ``chat_template_kwargs.enable_thinking: false`` (the vLLM/Qwen
    spelling); a model that reads another switch never sees it.

    A unit declares its spelling as ``thinking_off``: request fields to add
    when a request turns thinking off explicitly. ``chat_template_kwargs`` in
    it merges into the caller's (the caller's own kwargs win); any other field
    is set unless the caller set it. Anything else passes byte for byte.

    Inkling-2-Mini always reasons. Its template reads only ``reasoning_effort``
    (default 0.9), and effort "none" only shortened the reasoning (median 2382
    to 1463 tokens over five seeds). On histo's 10k-character story prompt it
    still reasoned past 16000 tokens and never answered (2026-11-30). llama.cpp's
    ``thinking_budget_tokens`` ends the thinking: at 1024 the same prompt
    answered in 1702 tokens and 45 s. At 0 the model looped on empty thinking
    blocks until max_tokens, so its unit declares a budget, never 0:
    ``{"chat_template_kwargs": {"reasoning_effort": "none"},
    "thinking_budget_tokens": 1024}``."""
    off = spec.get("thinking_off")
    if not (isinstance(off, Mapping) and off and path.endswith("completions")):
        return body
    try:
        req = json.loads(body)
    except ValueError:
        return body
    kw = req.get("chat_template_kwargs") if isinstance(req, dict) else None
    if not (isinstance(kw, dict) and kw.get("enable_thinking") is False):
        return body
    for key, value in off.items():
        if key == "chat_template_kwargs" and isinstance(value, Mapping):
            req["chat_template_kwargs"] = {**value, **kw}
        else:
            req.setdefault(key, value)
    # A unit that can only BUDGET its reasoning still reasons (`can_think_off`), and the
    # reasoning comes out of the same token allowance. The caller's limit was meant for
    # the answer: add the budget to it, so a named unit asked for no thinking still
    # answers instead of returning empty `content` (Inkling at max_tokens 40).
    budget = next((off[k] for k in THINKING_BUDGET_FIELDS if k in off), None)
    if isinstance(budget, (int, float)) and budget > 0:
        for limit in ("max_tokens", "max_completion_tokens"):
            if isinstance(req.get(limit), int) and req[limit] > 0:
                req[limit] = req[limit] + int(budget)
    return json.dumps(req).encode()


ENGINES: "dict[str, Engine]" = {}


def register(engine: Engine) -> None:
    ENGINES[engine.name] = engine


def engine_for(spec: Mapping) -> Engine:
    """The engine a unit spec selects. Unknown is a STARTUP ERROR naming the
    engine — a unit must not sit in the catalogue looking loadable and then
    fail on its first request (or, worse, fail silently and never serve)."""
    name = str(spec.get("engine") or "vllm")
    engine = ENGINES.get(name)
    if engine is None:
        raise ValueError(
            f"unit {spec.get('name')!r} names engine {name!r}, which is not "
            f"installed (known: {', '.join(sorted(ENGINES)) or 'none'})")
    return engine


# Import-and-register at the bottom: the modules above this line must not need
# the registry to exist yet.
from . import strata as _strata        # noqa: E402
from . import vllm as _vllm            # noqa: E402
from . import llamacpp as _llamacpp    # noqa: E402

register(_vllm.VllmEngine())
register(_strata.StrataEngine())
register(_llamacpp.LlamaCppEngine())
