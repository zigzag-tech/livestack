## Context

Two seconds of quiet protects existing readers. On a service restart the listening socket closes until the next Python interpreter is ready. Any new connection during that time fails before a route decision can be made.

## Goals / Non-Goals

Keep the same kernel accept queue on a compatible requester. Preserve both quiet checks and local-only binding. Do not add an alternate endpoint, a retry, wait extensions, new durable state, background services or online inference.

## Decisions

The guard owns the existing archive lock, archive pair and settings exchange. The running requester owns the listener and advertises a versioned capability only when managed. Retain a duplicate across Uvicorn shutdown. After an authenticated local process signal and a verified archive switch, execute the same interpreter in the canonical directory, passing only a listener descriptor and the new pinned revision in addition to the unchanged environment. Clear descriptor inheritance in the new image. The service manager still owns the same process.

The guard addresses the exact verified process through its PID descriptor. A compatible live source must advertise the capability and a compatible candidate must import it. Require the same kernel socket and process after the image changes. A failed handoff stops the activation and retains the bounded recovery pair. Older sources keep the explicit first-install procedure. The first transition can still have a connection gap.

The TCP accept queue is bounded by the server and kernel backlog. Ordinary caller deadlines still apply. Active requests keep their existing id. New arrivals use the normal one-request route and decision ledger in _plans/decision-ledger.md. An installer records no synthetic placements.

## Risks / Trade-offs

A program that never starts can still exceed client deadlines. Probe the staged code and fail closed on an unexpected installation. Keep incompatible environments outside this protocol. Prove overlap with a request arriving during a controlled pause in the new image, never by inducing a real outage.
