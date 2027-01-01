## Why

Windows users should contribute native CUDA image and speech inference to Harmony without WSL. XC Win One will receive an RTX 3090 shortly; prepare and validate its software now, keeping GPU qualification pending until the card is installed.

## What Changes

- Add reusable native Windows supervision, staged readiness checks and installation for existing inference workers.
- Make host-memory measurements portable, using Windows physical-memory APIs and explicit unknown readings on failure.
- Prepare the existing Diffusers image, Qwen3-ASR Transformers and PyTorch TTS runtimes with Windows-specific dependencies and configuration.
- Keep GPU workers out of fleet membership until hardware and runtime checks succeed; preserve normal Harmony admission and eviction.
- Record machine preparation and a repeatable post-install GPU qualification procedure. Keep Lima Win and existing WSL workloads running during preparation.

## Capabilities

### New Capabilities
- `native-windows-inference`: supervised, staged CUDA inference on Windows with truthful readiness and a hardware qualification gate.

### Modified Capabilities

None. Existing fleet routing and inference contracts remain unchanged.

## Impact

Livestack node kit, Windows deployment scripts, PolyASR/PolyTTS integration, and additive XC Win One configuration. Realises the platform-independent engine/lifecycle boundary in `_plans/harmony-engine-units.md`; its current vLLM/Strata launch examples assume Linux and do not establish Windows inference support. Does not port upstream vLLM or remove WSL.
