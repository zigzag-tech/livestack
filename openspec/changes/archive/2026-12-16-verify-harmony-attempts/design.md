## Context

Harmony's authority persists jobs, attempts, worker observations and pinned releases in SQLite. Workers send job ID, attempt ID, boot, fence, input digest and release identity. A surviving execution has no right to commit after revocation.

## Goals / Non-Goals

Model one job and one replacement on separate hosts. Probe a sibling's capacity while the first attempt awaits cleanup. Exercise the original single-platform selection. Multi-platform choice, full queue fairness, exclusive devices and remote transfer are separate verification boundaries.

## Decisions

Use discrete lease and cleanup events with a real injected clock in replay. Preserve cleanup debt across restart and release only the resource charge after prolonged silence. Distinguish committed success from lost responses using the exact original receipt. Include a positive reachability witness and one control per unsafe transition. A single happy path would omit delayed messages.

## Risks / Trade-offs

The bounded model assumes serial committed store transitions and durable SQLite. Liveness assumes fair retries, a responsive eligible replacement, eventual delivery and eventual worker cleanup. A silent worker can retain cleanup debt indefinitely.

## Migration Plan

Run as advisory on isolated databases. Dropping the checks reverses adoption without changing durable state.
