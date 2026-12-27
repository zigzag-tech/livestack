"""Opt-in, mesh-only Harmony chat route. No GPU admission on a credit hit."""
import asyncio
import hmac
import json
import logging
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from livestack_node.requirements import attrs_meet
from request_language import derived_requirements, requirement_from

# Artificial Analysis Intelligence Index v5.1.1, by actual effort, 2026-12-28.
# https://artificialanalysis.ai/models/{gpt-6-luna,claude-haiku-5-5}
LUNA = "gpt-6-luna"
HAIKU = "claude-haiku-5-5"
ENDPOINTS = {LUNA: "https://api.openai.com/v1/chat/completions",
             HAIKU: "https://api.anthropic.com/v1/chat/completions"}
PROFILES = [(LUNA, "high", 19), (LUNA, "xhigh", 21), (LUNA, "max", 24),
            (HAIKU, "high", 26)]
LOG = logging.getLogger("harmony.credits")


Limit = Annotated[int, Field(ge=0)] | Literal["provider"]


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    clients: dict[str, SecretStr] = Field(min_length=1)
    openai_cents: Limit
    anthropic_cents: Limit


def candidates(body):
    need = requirement_from(body)
    if not need or need.get("class") != "llm":
        return
    implied = derived_requirements("chat/completions", body)
    if (body.get("grammar") or body.get("json_schema") or body.get("n", 1) != 1 or body.get("structured_outputs")
            or body.get("logprobs") or body.get("harmony_regions")):
        return
    seen = set()
    for model, effort, score in PROFILES:
        if model in seen or (model == LUNA and body.get("tools")):
            continue
        attrs = {"class": "llm", "locality": "external", "model": model,
                 "aa_index": score, "thinking": True, "context_len": 1_000_000,
                 "tools": model == HAIKU, "structured_output": model == LUNA}
        if attrs_meet(attrs, need) and attrs_meet(attrs, implied):
            seen.add(model)
            yield model, effort


class Ledger:
    """One counter per provider per UTC month. Units of USD 0.0000001."""
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS spend (month TEXT, model TEXT, "
                        "amount INTEGER NOT NULL, PRIMARY KEY(month, model))")

    def reserve(self, month, model, amount, cents):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM spend WHERE month < ?", (month,))
            db.execute("INSERT OR IGNORE INTO spend VALUES (?, ?, 0)", (month, model))
            if cents == "provider":
                return True
            return db.execute("UPDATE spend SET amount=amount+? WHERE month=? AND model=? "
                                   "AND amount+?<=?", (amount, month, model, amount,
                                                      cents * 100_000)).rowcount == 1

    def settle(self, month, model, reserved, usage):
        prompt, output = usage["prompt_tokens"], usage["completion_tokens"]
        if any(type(n) is not int or n < 0 for n in (prompt, output)):
            raise ValueError("invalid token counts")
        # Standard tier. Round long-context input and output up to double.
        cost = (prompt + 5 * output) * (2 if prompt >= 100_000 else 1)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE spend SET amount=amount+? WHERE month=? AND model=?",
                            (cost - reserved, month, model))


def events(reply):
    # Buffer upstream so a failed attempt cannot leak a partial turn before fallback.
    base = {k: reply[k] for k in ("id", "model", "created")}
    base["object"] = "chat.completion.chunk"
    choice = reply["choices"][0]
    message = choice["message"]
    delta = {"role": "assistant", "content": message.get("content")}
    if message.get("tool_calls"):
        delta["tool_calls"] = [dict(call, index=i) for i, call in enumerate(message["tool_calls"])]
    for part, reason in [(delta, None), ({}, choice["finish_reason"])]:
        obj = dict(base, choices=[dict(index=0, delta=part, finish_reason=reason)])
        if reason:
            obj["usage"] = reply["usage"]
        yield "data: " + json.dumps(obj) + "\n\n"
    yield "data: [DONE]\n\n"


def create_app(directory=None):
    root = directory or Path.home() / ".config/harmony-credits"
    try:
        policy = Policy.model_validate_json((root / "policy.json").read_bytes())
    except ValueError:
        raise RuntimeError("invalid Harmony credit policy") from None
    tokens = [s.get_secret_value() for s in policy.clients.values()]
    if any(len(t) < 32 or not t.isascii() for t in tokens):
        raise ValueError("use random ASCII client credentials of at least 32 characters")
    keys = {LUNA: (root / "openai-key").read_text().strip(),
            HAIKU: (root / "claude-key").read_text().strip()}
    limits = {LUNA: policy.openai_cents, HAIKU: policy.anthropic_cents}
    ledger = Ledger(root / "usage.sqlite")
    cooldown = {}
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        auth = request.headers.get("authorization", "").encode()
        if not any(hmac.compare_digest(auth, ("Bearer " + t).encode()) for t in tokens):
            raise HTTPException(401, "Harmony client credential required")
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 256_000:
                raise HTTPException(413, "use local route for large requests")
            raw.extend(chunk)
        try:
            body = json.loads(raw)
        except ValueError:
            raise HTTPException(400, "invalid JSON") from None
        if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
            raise HTTPException(400, "expected chat messages")
        limit = body.get("max_completion_tokens", body.get("max_tokens", 4096))
        if type(limit) is not int or not 0 < limit <= 32768:
            raise HTTPException(422, "unsupported output budget")
        for model, effort in candidates(body):
            if cooldown.get(model, 0) > time.monotonic():
                continue
            payload = {k: body[k] for k in ("messages", "tools", "tool_choice", "response_format",
                                             "parallel_tool_calls") if k in body}
            payload.update(model=model, reasoning_effort=effort)
            payload["max_completion_tokens" if model == LUNA else "max_tokens"] = limit
            if model == LUNA:
                payload["store"] = False
            month = datetime.now(timezone.utc).strftime("%Y-%m")
            # Reserve even a full context at long-context prices. Ambiguous failures
            # keep their reservation, including process loss while a call is running.
            reserved = 2 * (1_050_000 + 5 * limit)
            if limits[model] == "provider":
                reserved = 0
            if not ledger.reserve(month, model, reserved, limits[model]):
                continue
            try:
                async with httpx.AsyncClient(timeout=90, trust_env=False) as client:
                    response = await asyncio.wait_for(client.post(
                        ENDPOINTS[model], json=payload,
                        headers={"Authorization": "Bearer " + keys[model]}), 100)
                response.raise_for_status()
                reply = response.json()
                ledger.settle(month, model, reserved, reply["usage"])
                choice = reply["choices"][0]
                if choice["finish_reason"] not in ("stop", "tool_calls") or not (
                        choice["message"].get("content") or choice["message"].get("tool_calls")):
                    raise ValueError("incomplete response")
                if body.get("stream"):
                    return StreamingResponse(list(events(reply)), media_type="text/event-stream")
                return reply
            except (httpx.HTTPError, asyncio.TimeoutError, KeyError, TypeError, IndexError, ValueError) as exc:
                status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                LOG.warning("credit route %s: %s status=%s", model, type(exc).__name__, status)
                delay = 60
                if isinstance(exc, httpx.HTTPStatusError):
                    message = exc.response.text[:2048].lower()
                    if status in (401, 402, 403) or "insufficient_quota" in message or "credit balance" in message:
                        delay = 3600
                    if status in (400, 401, 402, 403, 404, 422, 429):
                        ledger.settle(month, model, reserved, dict(prompt_tokens=0, completion_tokens=0))
                cooldown[model] = time.monotonic() + delay
        raise HTTPException(503, "no eligible credit route available")

    return app
