"""Make the stable part of a prompt reusable on an engine that only resumes from a checkpoint.

Some models (hybrid/recurrent ones such as qwen4_35b on llama.cpp) can reuse a cached prompt only from a
checkpoint, and llama-server leaves one about 132 tokens before the END of a prompt. Two prompts that share their
first 2,000 tokens and then differ for 400 therefore reuse nothing. Reading the shared part once ON ITS OWN leaves
the checkpoint where it is useful (both servers, 2026-12-10: 0 of ~2,540 tokens reused unprimed, ~1,980 primed;
openspec change `llm-prefix-affinity`).

The caller says where its stable part ends: `"harmony_prefix": {"message": 0, "chars": 8123}`: the first `chars`
characters (code points) of that message, and every message before it, are the same from call to call. `message`
defaults to 0. The node primes that part inside the caller's own slot right before the request, so the tokens are
read once either way and the first request costs little more than it did.

A handle is a hash of the text itself, so it cannot name the wrong prompt, and it is only ever a hint: a prime that
fails, or text that was evicted since, costs time and never the request. No prompt text is kept or logged.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from typing import Optional

FIELD = "harmony_prefix"
# Below this the prime's own round trip costs more than the reading it saves.
MIN_CHARS = 2000
# Handles remembered per unit. The engine's prompt cache holds about 27 prompts (8 GiB), so more are never all held.
MAX_HANDLES = 32
# Primed and still not reused: priming does not help this text here. Do not pay for it again this soon.
USELESS_FOR_S = 600.0
PRIME_TIMEOUT_S = 30.0
# What shapes the rendered prompt besides the messages; everything else is sampling or ours.
_SHAPES_PROMPT = ("model", "tools", "tool_choice", "chat_template_kwargs", "reasoning_effort")


def parse(body) -> "tuple[int, int] | None":
    """`(message, chars)`, or None when the request marks nothing. Malformed is a ValueError."""
    mark = body.get(FIELD) if isinstance(body, dict) else None
    if mark is None:
        return None
    if not isinstance(mark, dict):
        raise ValueError(f"{FIELD} must be an object: {{\"message\": 0, \"chars\": N}}")
    i, n = mark.get("message", 0), mark.get("chars")
    if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in (i, n)):
        raise ValueError(f"{FIELD}.message and {FIELD}.chars must be whole numbers from 0")
    return i, n


def prime_body(body: dict, mark: "tuple[int, int]") -> "tuple[str, dict] | None":
    """`(handle, request)` that reads only the stable part, or None when there is nothing worth priming."""
    i, n = mark
    msgs = body.get("messages")
    if not isinstance(msgs, list) or i >= len(msgs) or not isinstance(msgs[i], dict):
        return None
    text = msgs[i].get("content")
    if not isinstance(text, str) or n < MIN_CHARS or n >= len(text):
        return None
    out = {k: body[k] for k in _SHAPES_PROMPT if k in body}
    out["messages"] = msgs[:i] + [{**msgs[i], "content": text[:n]}]
    raw = json.dumps(out, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    handle = hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    return handle, {**out, "max_tokens": 1, "temperature": 0, "stream": False}


class Primed:
    """Which handles each engine process has read. Keyed by the process, so a restarted engine holds nothing."""

    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._engine: "dict[str, object]" = {}
        # handle -> (tokens read by the prime, useless until)
        self._held: "dict[str, OrderedDict[str, tuple[int, float]]]" = {}

    def _rows(self, unit: str, engine) -> "OrderedDict[str, tuple[int, float]]":
        if unit not in self._held or self._engine.get(unit) != engine:
            self._engine[unit], self._held[unit] = engine, OrderedDict()
        return self._held[unit]

    def state(self, unit: str, engine, handle: str) -> str:
        """`held`, `new` (prime it), or `useless` (primed recently and not reused)."""
        with self._lock:
            rows = self._rows(unit, engine)
            row = rows.get(handle)
            if row is None:
                return "new"
            rows.move_to_end(handle)
            if not row[1]:
                return "held"
            if self._clock() < row[1]:
                return "useless"
            del rows[handle]
            return "new"

    def mark(self, unit: str, engine, handle: str, tokens: int) -> None:
        with self._lock:
            rows = self._rows(unit, engine)
            rows[handle] = (tokens, 0.0)
            rows.move_to_end(handle)
            while len(rows) > MAX_HANDLES:
                rows.popitem(last=False)

    def served(self, unit: str, engine, handle: str, cached: Optional[int], just_primed: bool) -> None:
        """What the engine said it reused. Under half of the primed part means it is gone: forget it, so the next
        request primes again; if it was primed for this very request, priming does not help here."""
        if cached is None:
            return
        with self._lock:
            rows = self._rows(unit, engine)
            row = rows.get(handle)
            if row is None or row[1] or cached * 2 >= row[0]:
                return
            if just_primed:
                rows[handle] = (row[0], self._clock() + USELESS_FOR_S)
            else:
                del rows[handle]
