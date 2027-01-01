## Context

Host admission already grants a bounded FIFO wait. A request whose place never becomes eligible has no planner answer. The broker currently returns a free-text refusal. The language facade labels this unsatisfied and the router reports an unavailable target. A timeout, a string match or a generic 503 cannot prove that no model ran.

## Goals / Non-Goals

Preserve a specific proof that a caller exhausted its explicit wait before admission. Keep the engine and first-in-line planner refusals distinct. Do not modify the budget or add an inference route.

## Decisions

The host broker owns its in-memory queue keys and request ids. It adds a stable code only on the ungranted deadline branch behind earlier work. Existing reason and grant fields remain. The language facade checks the exact denial shape from the broker, a positive explicit language request wait and a spent monotonic deadline. A caller cannot supply this proof through the request body. The response uses the existing queue deadline envelope. Use the resident queue's one-second minimum backoff without claiming a predicted completion time. Keep free text and request ids out of the reply. An inconsistent queue error fails closed before a device can be loaded.

The demand log keeps the original request id and HTTP outcome with no fabricated engine slot, generated token count or local queue receipt. The router continues to record the target and attempt result. No new placement is made, no second dispatch is started here, and no durable state is added. The host remains the sole placement authority.

## Risks / Trade-offs

Classifying a placement failure as unstarted could double-charge capacity or replay a completed request. Tests hold the actual host queue, prove that no grant or engine request occurs, and check refusal, immediate, malformed and positive controls. An unrecognized or older response retains existing handling. Roll out through normal host and language releases, separately from the router. Use the same guarded path for rollback. New and old revisions can coexist.
