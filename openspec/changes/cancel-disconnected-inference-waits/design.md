## Context

Uvicorn delivers an ASGI disconnect event. It need not cancel the application task when the peer closes a TCP connection. Checking only before engine dispatch cannot withdraw a parked queue ticket. An upstream router can hide the original disconnect from the serving node indefinitely.

## Decisions

- Observe disconnect only after the body has been fully read. The request owns one outstanding operation at a time. Stop listening before streaming begins so the streaming response owns its receive channel.
- Cancel and join the outstanding operation on a confirmed disconnect or cancellation by a parent. Reclaim the slot or response if completion wins the cancellation race. The pooled client stays available to unrelated requests.
- Let the existing queue withdraw its ticket. Keep successful service, refusal codes, deadlines, priority order, and active reader accounting. Close on abandoned chat, completion and classifier requests. Leave speech and embeddings routing alone.
- Verify over actual TCP sockets with a held slot, first direct and then through the router. Establish a live peer that still receives its answer. Keep all test traffic on loopback.

## Rollout

Observe the named disconnect outcome and queue pressure separately. Activate services only through their guarded rollout mechanism. Roll back by selecting the preceding known service pin through the same guards.
