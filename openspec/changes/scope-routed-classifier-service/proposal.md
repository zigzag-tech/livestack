## Why

A worker recorded 105 classifier completions during an interval in which the public router sent 24 one-token requests there. In one requirement group 68 of 81 completions computed fewer than 100 tokens. In the other group only one of 24 did. The pooled lower median priced work with hundreds of fresh input tokens as a near cache hit.

## What Changes

- Count only a routed, single-question classification with a verified successful outer response in published classifier service timing.
- Preserve actual local engine-slot duration and the worker queue's existing population. Prevent direct traffic, multiple questions, canceled readers, remote responses and invalid classifications from affecting placement evidence.
- Preserve the size, time, count and adjustment limits and the existing placement and replay contract.

## Impact

Only the normal classifier's internal chat and process-local history on updated workers. No new caller parameters, service, placement target, model, resident memory request or output-token allowance.
