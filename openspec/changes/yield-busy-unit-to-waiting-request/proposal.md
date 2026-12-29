# Why

On 24 December 2026 a two-card FLUX request on xc-tower-ubuntu waited 25 minutes behind `qwen4_35b`, a less important unit that was answering a steady stream of calls. The planner evicts idle units only. It saw an idle instant three times. Twice a new call reached the unit before the eviction did and the node refused it with a 409. Nothing told the stream to stop, although zz-leaky and zz-whitby served the same unit.

## What Changes

- The planner asks a busy unit to yield when a waiting request outranks it, its protection has run out, and another host holds the unit warm.
- The broker answers with the unit drain it already has, held for the waiting request and closed with it.
- A node reports which units can yield, and sends the callers of a yielding unit to the warm copy.
- An eviction the node refuses is a wait, not a planning fault, and leaves nothing in the reservation ledger.

## Capabilities

### Modified Capabilities

- `harmony-drain-restart`: a drain may belong to a waiting admission.

## Impact

Planner, host broker, drain records and the Harmony LLM node. No unit, model or host is named. Units whose nodes do not report `can_yield` behave as before. A yielding unit leaves its card sooner, so fewer copies serve its callers until it is loaded again.
