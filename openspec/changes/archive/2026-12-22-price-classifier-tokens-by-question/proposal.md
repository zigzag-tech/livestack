# Price classification by its output contract

## Why

The typed decision contract in `_plans/fleetd-wovine-jev.md` fixes the question branches while `_plans/decision-ledger.md` requires explainable routing. The output estimate described in HARMONY.md still treats a classification without a chat limit as a 512-token chat. Simple Jev actually generates one token per question. An inflated estimate can prefer a busy high-throughput server over an available nearby one. The router also adds that inflated cost to its view while the request is running.

## What Changes

Compute an output-token estimate from the bounded question count for classification. Pass the same value to placement, any existing re-selection, the route record and outstanding-send accounting. Preserve request bodies and all eligibility, queue and authentication rules.

## Capabilities

### Modified Capabilities

- `harmony-llm-routing` prices a classifier request by its known number of output branches.

## Impact

Only the request router and its tests and documentation. No new inference, authority, backend, admission override or storage.
