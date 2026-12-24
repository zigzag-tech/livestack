## Context

A proxy consumes the request body and then owns the ASGI disconnect reader until inference starts. The local broker works on a separate connection. Its FIFO checks for caller departure, but canceling a Python executor future leaves a blocking socket open. An observed 499 indicates abandonment by response time. It gives no timestamp for when the client left.

## Goals / Non-Goals

Release a queued admission upon observed disconnect or task cancellation. Preserve the queue deadline and downstream execution semantics for a connected caller. This does not attempt to cancel an already committed shared engine load, revoke a grant, modify device leases or take a new route.

## Decisions

- Reuse the same disconnect monitor as the serving queue, with one reader at a time. Supply a distinct transport cancellation handle per blocking call and cut the socket on cancellation. Only ordinary local admission needs the new optional argument.
- Include retry delays, pre-grant and post-grant checks. If the broker answers at the same time as the disconnect, avoid starting engine work after the disconnect is visible. Include re-admission after an eviction. Account for elapsed broker time and let the proxy release its slot through its normal error path.
- Keep the existing path for callers without a disconnect reader. Do not change the transport for other clients. The client and facade must ship together. A missing cancellation interface must fail verification.

## Risks / Trade-offs

An in-progress connection may return after cancellation. The transport checks its cancellation handle before writing the request. A broker that already committed a placement owns that transaction. Tests cover the connection reaching the broker and a live successor, plus actual connected refusal and cancellation during retry.

## Migration Plan

Exercise the isolated server, broker and queue before deploying a matched worker release with the normal drain guard. Revert the worker release as a unit if live request accounting or admission behavior regresses.
