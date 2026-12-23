## Context
A daemon thread fetches each configured view. The request path reads its cache. The process can accept traffic before any thread has installed a first view. Waiting for discovery before binding the listener would replace 503s with connection errors.

## Goals / Non-Goals
Keep the listener available. Bound delay independently of request count. Preserve the existing request path, regional policy, stale limits and disabled refresh mode.

## Decisions
Use one event per application lifetime. The first valid HTTP success that publishes a hosts map signals it on the event loop. Share a monotonic startup deadline of at most three seconds, bounded also by the configured fetch timeout. No request starts a network probe or extends the deadline. A request awaits the signal after input validation where possible, then uses normal selection and explicit failure reporting. Health responds immediately using cached discovery state. Public responses do not identify providers. End the refresher threads on shutdown and ignore notifications to a closed event loop.

## Risks / Trade-offs
The first requests can incur discovery latency. A missing or slow broker still gives an explicit refusal after the shared deadline. No attempt is repeated. Test delayed success, failed discovery, concurrent requests, cancellation, shutdown and late recovery. Do not interrupt active production requests to test this change.
