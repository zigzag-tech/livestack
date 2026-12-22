## Why

At 22:05 UTC on December 22 the node and the broker both reported a drained LLM facade. Two cold calls that had arrived before the drain lost their connections around activation. They were outside the measured engine, loading and queue windows. The fleet broker design in `_plans/fleet-broker.md` predates the separate HTTP admission and local engine queues. A placement snapshot cannot show work waiting between them.

## What Changes

- Track ongoing requests at the HTTP boundary, including requests reading their bodies, waiting for placement, proxying and streaming.
- Guard node drains with that observation and defer matching new cold admissions at the node. Keep the queue fence for resident and per-unit drains.
- Require transport evidence before activating a legacy local LLM facade without that observation. Refuse unreadable or busy handovers and report why.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `harmony-drain-restart` — include pre-admission requests when establishing node quiescence.

## Impact

LLM facade, safe restart, drain action checks and real HTTP tests. Leave the planner, urgency, inference need, credentials, model selection and owner namespace unchanged.
