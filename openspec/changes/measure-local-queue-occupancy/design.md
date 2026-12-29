## Context

A routing prelude can last tens of seconds. Even when a demand record describes a local answer, the HTTP timer starts before that prelude. Broker waiting and local waiting can also share the metering header. Neither value identifies a slot boundary.

## Goals / Non-Goals

Record what the local queue knew when it made the decision and when it held capacity. Keep the original demand fields, public headers, response bodies, routing and pricing intact. Never infer availability from requests without a complete interval.

## Decisions

The serving process owns the only durable copy through its existing bounded demand log. Its request ID already crosses the router boundary. No separate events, IDs, prompt data, extra I/O or cross-worker clock assumption are needed.

Use a fixed-size receipt for one asynchronous admission attempt. Capture depth, eligible predecessors, capacity, urgency, remaining caller allowance and forecast under the same queue condition as admission. Retain effective and original estimates when a revised forecast is considered. Use monotonic microsecond offsets from this request's own start for local arrival, decision and slot release. A grant uses the slot's true start. The first release under the lock closes its interval, including a grant discarded on disconnect. Snapshot only scalar fields before handing off to the demand writer. Leave an unavailable interval absent. Preserve refusal classes and distinguish a caller withdrawal.

## Risks / Trade-offs

Ledger rotation may occur sooner. The existing byte, file, age and asynchronous queue limits continue to apply. Only compare intervals from one uninterrupted worker with compatible clocks and checked coverage. Pre-upgrade records cannot provide exact capacity. Concurrent pre-admission work, failed or dropped records and clock jumps can limit reconstruction. Report those gaps.

## Migration Plan

Verify on a private worker, ship through normal review, adopt only at an idle guarded restart and read subsequent demand aggregates. A prior worker can ignore the optional receipt. No state conversion is needed.
