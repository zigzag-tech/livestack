## Context

On zz-joe a holder can be busy between admissions. On December 22 systemd listed two speech facades under both RequiredBy and BoundBy. A broker-only check returned drained while a speech request was waiting. The restart took down both facades. A missing server count is not evidence of idleness.

## Goals / Non-Goals

Protect dependent facades before the broker fence and again before the service manager acts. Keep broker admission completion and server activity separate. Do not stop, move or reconfigure a dependent independently. This check narrows but cannot close the race between the last activity sample and service manager dispatch.

## Decisions

The service manager owns its relationship graph, active state and main PIDs. Read reverse stop and restart relationships in bounded batches. Reject unresolved or excessive graphs. Match each active dependent to its own local TCP listening socket and a registered peer port. Never follow a peer-provided URL to issue a probe. Require loopback, the same unique owning PID and the existing facade's own in-flight count, residence, and health. Fail closed on unreadable or inconsistent state.

Require an idle interval before opening the broker drain so that pending work can finish admissions. Recheck after the broker reports drained. A changed graph, changed process, unexpected admission, or new busy indication ends the attempt before the restart and closes the owned drain. After restart require the same set of active services with responsive health and activity endpoints, allowing new work to have started. State remains in the existing host broker drain store. Only the returned drain ID crosses the mutation boundary. No additional ledger, persistent inventory or background task.

## Risks / Trade-offs

A non-facade with a stop dependency or a facade whose identity is hidden blocks rolling the broker until the operator can supply verifiable service information. A consistently busy system may prevent an update. Recheck the complete scope within the existing bounded wait and keep the running release on refusal.
