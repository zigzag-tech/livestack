"""Shared Harmony chat policy. Admit a local model only after checking credits."""
import asyncio
import hmac
import json
import logging
import math
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr

import fleet_route as fr
import luna_responses
from credit_ledger import CENT, HAIKU, LUNA, Ledger, Limit, price, window
from livestack_node.requirements import attrs_meet
from request_language import derived_requirements, requirement_from
from unit_queue import urgency_of, wait_budget

ROUTER = "http://127.0.0.1:8188/v1/chat/completions"
ENDPOINTS = {LUNA: "https://api.openai.com/v1/responses",
             HAIKU: "https://api.anthropic.com/v1/chat/completions"}
# Artificial Analysis Intelligence Index v5.1.1, actual effort, 2026-12-28.
# https://artificialanalysis.ai/models/{gpt-6-luna,claude-haiku-5-5}
# Anthropic's OpenAI compatibility layer ignores reasoning_effort. Haiku defaults to medium.
PROFILES = {LUNA: {"aa_index": 24, "context_len": 1_050_000, "tools": True},
            HAIKU: {"aa_index": 22, "context_len": 1_000_000, "tools": True}}
LOG = logging.getLogger("harmony.credits")


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    clients: dict[str, SecretStr] = Field(min_length=1)
    openai_cents: Limit
    anthropic_cents: Limit


def reservation(model, limit):
    return price(model, PROFILES[model]["context_len"], limit)


def candidates(body):
    need = requirement_from(body)
    if not need or need.get("class") != "llm":
        return
    implied = derived_requirements("chat/completions", body)
    if (body.get("n", 1) != 1 or any(body.get(k) for k in (
            "grammar", "json_schema", "structured_outputs", "logprobs", "harmony_regions",
            "stop", "logit_bias", "web_search_options", "audio", "functions"))):
        return
    # The credit estimate covers text and client-defined function calls only.
    # In particular, never pass a file reference or an audio part to a vendor.
    for message in body.get("messages", []):
        content = message.get("content")
        if content is not None and not isinstance(content, str) and not (
                isinstance(content, list) and all(isinstance(part, dict) and part.get("type") == "text"
                                                 and isinstance(part.get("text"), str) for part in content)):
            return
    tools = body.get("tools") or []
    if not isinstance(tools, list) or any(not isinstance(t, dict) or t.get("type") != "function"
                                          or not isinstance(t.get("function"), dict) for t in tools):
        return
    fmt = body.get("response_format") or {}
    if not isinstance(fmt, dict) or fmt.get("type", "text") not in ("text", "json_schema", "json_object"):
        return
    # Prefer Haiku for function calling, then Luna through the Responses API.
    strict = (fmt.get("type") == "json_schema" and isinstance(fmt.get("json_schema"), dict)
              and fmt["json_schema"].get("strict") is True)
    for model in ((HAIKU, LUNA) if tools else (LUNA, HAIKU)):
        profile = PROFILES[model]
        if model == HAIKU and (fmt and not strict or any(
                (t.get("function") or {}).get("strict") for t in tools)):
            continue
        attrs = {"class": "llm", "locality": "external", "model": model, "thinking": True,
                 "structured_output": model == LUNA or strict, **profile}
        if attrs_meet(attrs, need) and attrs_meet(attrs, implied):
            yield model


def provider_payload(body, model, limit):
    payload = {k: body[k] for k in ("messages", "tools", "tool_choice", "response_format",
                                     "parallel_tool_calls") if k in body}
    payload["model"] = model
    if model == HAIKU:
        payload["max_tokens"] = limit
    # Overlord uses an assistant "{" prefill on local engines. Hosted chat expects a
    # complete turn. Keep the original body intact in case the local router needs it.
    messages = body["messages"]
    if (len(messages) >= 2 and messages[-1].get("role") == "assistant"
            and messages[-1].get("content") == "{" and not messages[-1].get("tool_calls")):
        payload["messages"] = [*messages[:-1], {"role": "user", "content": "Return only a JSON object."}]
        if model == LUNA:
            payload.setdefault("response_format", {"type": "json_object"})
    return luna_responses.request_body(payload, limit) if model == LUNA else payload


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


async def local_chat(client, request, raw, wait):
    # The shared-policy bearer and provider keys never cross this boundary.
    headers = {k: v for k, v in request.headers.items()
               if k in {"x-harmony-owner", "x-request-id", "x-harmony-wait-s"}}
    headers["content-type"] = "application/json"
    req = client.build_request("POST", ROUTER, headers=headers, content=raw, timeout=wait + 310)
    try:
        upstream = await fr.while_connected(request, client.send(req, stream=True), fr.discard_response)
    except httpx.HTTPError as exc:
        LOG.error("local Harmony router: %s", type(exc).__name__)
        raise HTTPException(502, "Harmony router unavailable") from None

    async def relay():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        finally:
            await upstream.aclose()

    kept = {k: v for k, v in upstream.headers.items()
            if k.startswith("x-harmony-") or k in {"content-type", "retry-after", "x-request-id"}}
    kept["x-harmony-route"] = "local"
    return StreamingResponse(relay(), status_code=upstream.status_code, headers=kept)


def billing_refusal(response):
    # Distinguish exhaustion from a temporary rate limit. Never log a provider
    # response body: a rejected credential or part of a prompt can be in it.
    return response.status_code == 402 or any(code in response.text[:4096].lower() for code in (
        "credit_balance_exhausted", "insufficient_quota", "credit balance is too low",
        "spend_limit_exceeded", "billing_hard_limit_reached"))


def read_policy(root):
    try:
        policy = Policy.model_validate_json((root / "policy.json").read_bytes())
        tokens = [s.get_secret_value() for s in policy.clients.values()]
        if len(set(tokens)) != len(tokens) or any(len(t) < 32 or not t.isascii() for t in tokens):
            raise ValueError("client credentials must be strong and distinct")
        return tokens, {LUNA: policy.openai_cents, HAIKU: policy.anthropic_cents}
    except (OSError, ValueError):
        # Validation errors can contain the entire policy, including credentials.
        raise RuntimeError("invalid Harmony credit policy") from None


def create_app(directory=None):
    root = directory or Path.home() / ".config/harmony-credits"
    read_policy(root)
    keys = {LUNA: (root / "openai-key").read_text().strip(),
            HAIKU: (root / "claude-key").read_text().strip()}
    ledger = Ledger(root / "usage.sqlite")
    cooldown = {}

    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(timeout=90, trust_env=False) as client:
            app.state.client = client
            yield

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    def authenticate(request):
        # Read the atomically replaced file so new grants and revocations need no restart.
        try:
            tokens, limits = read_policy(root)
        except RuntimeError:
            raise HTTPException(503, "invalid Harmony credit policy") from None
        auth = request.headers.get("authorization", "").encode()
        if not any(hmac.compare_digest(auth, ("Bearer " + t).encode()) for t in tokens):
            raise HTTPException(401, "Harmony client credential required")
        return limits

    @app.get("/harmony/credits")
    async def credits(request: Request):
        limits = authenticate(request)
        providers = ledger.status(limits)
        for model, state in providers.items():
            state["aa_index"] = PROFILES[model]["aa_index"]
            state["effort"] = "max" if model == LUNA else "medium"
            state["cooldown_seconds"] = max(0, math.ceil(cooldown.get(model, 0) - time.monotonic()))
            state["minimum_reservation_usd"] = reservation(model, 1) / (100 * CENT)
        return JSONResponse({"source": "harmony_ledger", "providers": providers},
                            headers={"Cache-Control": "no-store"})

    @app.post("/v1/chat/completions")
    async def chat(request: Request):
        limits = authenticate(request)
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 4 * 1024 * 1024:
                raise HTTPException(413, "Harmony request too large")
            raw.extend(chunk)
        try:
            body = json.loads(raw)
        except ValueError:
            raise HTTPException(400, "invalid JSON") from None
        if (not isinstance(body, dict) or not isinstance(body.get("messages"), list)
                or not body["messages"] or not all(isinstance(msg, dict) for msg in body["messages"])):
            raise HTTPException(400, "expected chat messages")
        try:
            wait = wait_budget(body)
            urgency_of(body)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        limit = body.get("max_completion_tokens", body.get("max_tokens", 4096))
        if type(limit) is not int or limit <= 0:
            raise HTTPException(422, "invalid output budget")
        try:
            if len(raw) <= 256_000 and limit <= 32768:
                try:
                    reply = await hosted_chat(request, body, limit, limits)
                    if reply is not None:
                        return reply
                except sqlite3.Error as exc:
                    LOG.error("credit accounting unavailable: %s", exc)
            return await local_chat(app.state.client, request, bytes(raw), wait)
        except fr.CallerGone:
            raise HTTPException(499, "caller disconnected") from None

    async def hosted_chat(request, body, limit, limits):
        for model in candidates(body):
            if cooldown.get(model, 0) > time.monotonic():
                continue
            period, cents = window(limits[model], datetime.now(timezone.utc))
            if cents == 0:
                continue
            try:
                payload = provider_payload(body, model, limit)
            except (TypeError, ValueError, KeyError):
                # Preserve request dialects this provider cannot represent.
                continue
            # Reserve a full context at the highest price before the first network
            # write. Lost responses keep the reservation, including process loss.
            reserved = reservation(model, limit)
            if not ledger.reserve(period, model, reserved, cents):
                continue
            try:
                send = app.state.client.post(ENDPOINTS[model], json=payload,
                                             headers={"Authorization": "Bearer " + keys[model]})
                response = await fr.while_connected(request, asyncio.wait_for(send, 100), fr.discard_response)
                response.raise_for_status()
                reply = response.json()
                if model == LUNA:
                    reply = luna_responses.chat_reply(reply)
                ledger.settle(period, model, reserved, reply["usage"])
                choice = reply["choices"][0]
                if choice["finish_reason"] not in ("stop", "tool_calls") or not (
                        choice["message"].get("content") or choice["message"].get("tool_calls")):
                    LOG.warning("incomplete response from %s output=%d limit=%d",
                                model, reply["usage"]["completion_tokens"], limit)
                    continue
                headers = {"x-harmony-route": "credit", "x-harmony-model": model}
                if body.get("stream"):
                    return StreamingResponse(list(events(reply)), media_type="text/event-stream", headers=headers)
                return JSONResponse(reply, headers=headers)
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                exhausted = billing_refusal(exc.response)
                LOG.warning("credit route %s: status=%s exhausted=%s", model, status, exhausted)
                if status in (400, 401, 402, 403, 404, 422, 429):
                    ledger.settle(period, model, reserved, dict(prompt_tokens=0, completion_tokens=0),
                                  exhausted=exhausted)
                if not exhausted and status not in (400, 422):
                    cooldown[model] = time.monotonic() + (3600 if status in (401, 403) else 60)
            except (httpx.HTTPError, asyncio.TimeoutError, AttributeError, KeyError, TypeError, IndexError, ValueError) as exc:
                LOG.warning("credit route %s: %s", model, type(exc).__name__)
                cooldown[model] = time.monotonic() + 60
        return None

    return app
