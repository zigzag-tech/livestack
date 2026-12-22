## Why

A December 22 field sample found 25 of 27 finished-turn passes stopped at busy inference capacity. The M4 Max host already holds the same Qwen GGUF shards and llama.cpp build. Its host meter gave no available memory in the deployed environment. The llama.cpp engine unconditionally constructs a Linux prlimit command and reads NVIDIA-only accounting. The engine abstraction in `_plans/harmony-engine-units.md` assumes a Linux process boundary here.

## What Changes

- Support a native Darwin llama.cpp launch with conservative tokenization bounds and explicit Metal evidence.
- Measure host availability in process. Report one unified-memory charge for the owned child and refuse to invent readings.
- Bound the launch evidence retained while the server drains logs for the lifetime of the engine.
- Evaluate a catalog-generated trial behind the normal broker with the existing model, normal admission and an explicit trial requirement.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `measured-footprints` adds native unified-memory evidence for a Metal llama.cpp worker.

## Impact

The host memory probe, llama.cpp engine and tests change. Ordinary work must not use trial capacity. No alternate model, caller routing override, production traffic test or change to the scheduling policy.
