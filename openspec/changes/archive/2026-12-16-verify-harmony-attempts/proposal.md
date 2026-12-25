## Why

Benchday's fleet-tla-verification pilot 3.2 needs an executable boundary between the Harmony attempt ledger and handler registry. _plans/durable-workloads.md describes cleanup reservations as indefinite even though placement releases a silent worker's charge after the cleanup window.

## What Changes

Add a finite attempt model, deliberate defects and real SQLite replay. Correct the cleanup description. No scheduler rollout or policy changes.

## Capabilities

### New Capabilities

- `harmony-attempt-verification` validates retry, cancellation, charges and immutable handler identity.

## Impact

Advisory checks on the authority, registry and placement paths. Related roadmap https://benchday.app/s/P7DYNJHJ5Z.
