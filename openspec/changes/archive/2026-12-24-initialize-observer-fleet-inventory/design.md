## Context

The initial reconcile loop sleeps one interval. Descriptor reads alone do not record the current units. The first fleet reads can arrive before the scheduled inventory. Doing a new inventory per client would couple health traffic to the number of readers.

## Goals / Non-Goals

Expose an observed inventory at startup while keeping normal admission, refresh, plan and expiry behavior. This does not ensure an unregistered node is present or bypass any existing readiness checks.

## Decisions

Use the existing observation lock and a per-broker completion bit. A successful observe-only snapshot, whether initiated by the normal loop or the first fleet read, satisfies the requirement. The first read acquires the lock only without waiting, then checks again. Overlap produces a named HTTP 503 so that a recursive reader cannot deadlock the observer. Dispatching brokers, later reads and empty rosters do not drive a new observation. A real observation with no reported units is a valid result. A snapshot exception cannot complete initialization.

## Risks / Trade-offs

One cold reader pays the ordinary observation latency. Existing bounded concurrency and peer timeouts apply. Ordinary refreshes and concurrent registrations can still change the roster. A fresh selection is required before inference. Restore the previous observer build to remove the startup action.
