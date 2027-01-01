## Context

**2026-10-29 update:** the RTX 3090 installation is delayed several days while
XC Win One awaits a replacement PSU. Finish and verify software preparation
independently; retain real CUDA, GPU contention and fleet activation as explicit
pending gates. Service restart tests do not count as a machine reboot test.

XC Win One runs a native bounded workload worker already. Its future RTX 3090 is not installed. WSL currently consumes ~11.5 GiB resident and hosts an emulator, render containers and Benchday; Lima Win is a separate Hyper-V exit-node VM capped at 1 GiB. Neither is removed by this change.

## Goals / Non-Goals

Goals: reuse existing models and HTTP contracts for native Windows image generation, ASR and TTS; stage dependencies and services before hardware installation; report hardware-pending honestly; validate native supervision on the actual host.

Non-goals: upstream vLLM Windows port, automatic WSL removal, declaring GPU qualification from import tests, or changing fleet-wide authority configuration during staging.

## Decisions

1. Existing PyTorch/Diffusers/Transformers paths are preferred over substitute models. Avoid optional vLLM and FlashAttention requirements on Windows. Keep modality environments separate where Transformers constraints differ.
2. A reusable Windows inference supervisor owns service state, rotating child logs, and process containment. It launches a child suspended, assigns a kill-on-close Job Object, then resumes it. It waits for actual CUDA hardware and required software/model artifacts before launching. Its diagnostic endpoint distinguishes staged, missing GPU, failed preflight, running and failed child; running is not model qualification.
3. Staging disables automatic announcement explicitly, rather than advertising an unavailable GPU or pointing at a fake fleet broker. Existing admission/eviction contracts remain intact. Canonical provider activation, including Windows owner-control equivalence, remains a separate checked task before fleet activation.
4. Windows host-memory observations use the existing GlobalMemoryStatusEx wrapper; process RSS comes from psutil when present. Failed measurements remain unknown rather than zero.
5. Installer accepts explicit base Python, immutable code release, private environment/config, working directory and service name. It creates new dedicated inference services and does not edit the existing workload worker. Service-local proxy configuration never changes the machine-wide network environment.

Durable state: installer owns release manifests and configuration; the supervisor owns its status and rotating logs under the service state directory; model weights live in a shared content-addressed Hugging Face cache; each worker owns its activation measurements. Physical host id remains xc-win-1, while process/service ids identify modalities. Membership is enabled only after real device UUID resolution and qualification.

## Risks / Trade-offs

- Windows audio/codec wheels differ from Linux: resolve and import-test on Windows, including FFmpeg, ONNX and optional diarization.
- No GPU today: CUDA kernels, real outputs, VRAM release and fleet qualification stay visibly outstanding.
- WDDM per-process GPU accounting is incomplete: use live device/allocator measurements and test external contention after installation.
- Gated diarization weights require existing authorized credentials; do not claim downloaded models without checking their files.

## Migration Plan

Stage additive release/config/model caches, install new services, verify their missing-GPU state and Windows process cleanup. After hardware installation, run CUDA operations and real image/ASR/TTS fixtures; qualify admission, contention, eviction and reboot recovery before membership. Rollback stops only the newly installed inference services and selects a prior immutable release; model caches and WSL/Lima remain intact.
