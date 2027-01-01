## 1. Platform foundations

- [x] 1.1 Add Windows host RAM fallback; tests: native Windows physical-memory sample and portable meter regression tests; ledger: observations only, no placement changes.
- [x] 1.2 Add supervised inference child lifecycle and hardware/software preflight; tests: missing CUDA, failed imports, child exit, Job Object descendant cleanup on Windows; ledger: preparation status is distinct from inference evidence.
- [x] 1.3 Add Windows service installer and isolated staging configuration; tests: native PowerShell parsing, service start/stop and no fleet announcement; ledger: record release/config digests and service state.

## 2. Existing runtimes

- [ ] 2.1 Resolve and install native Windows image-generation dependencies; tests: import Diffusers/PyTorch/bitsandbytes and existing worker; ledger: record versions, CUDA pending separately.
- [ ] 2.2 Resolve and install native Windows Qwen3-ASR dependencies and audio tools; tests: model import, VAD/encoder, FFmpeg decode and existing server import; ledger: distinguish ASR, alignment and gated diarization preparation.
- [ ] 2.3 Resolve and install native Windows Qwen/VoxCPM TTS dependencies; tests: native imports and existing PolyTTS server integration; ledger: record supported and unresolved engines independently.
- [ ] 2.4 Stage model artifacts and worker configuration on XC Win One; tests: verify required model files and revisions; ledger: download success never counts as generated output.

## 3. Preparation deployment

- [ ] 3.1 Deploy additive preparation services and verify missing-GPU readiness; tests: native endpoint responses, logs, stop/restart and process cleanup; ledger: checked-in preparation receipt, no shared-service restart.
- [x] 3.2 Document supported runtimes, installation, rollback and post-card checks; tests: strict OpenSpec validation and document/config consistency; ledger: explicit remaining activation gates.

## 4. Hardware qualification and activation

- [ ] 4.1 After RTX 3090 installation, verify device UUID, real CUDA kernels, ASR/align/diarization, TTS and image fixtures plus repeated VRAM eviction; ledger: real input/output hashes, versions, latency and measured memory.
- [ ] 4.2 Complete equivalent Windows owner-control/activation integration and qualify normal fleet admission, contention, cancellation and reboot recovery before enabling membership; tests: authorized/unauthorized local control and cross-caller fleet checks; ledger: canonical activation receipt. No bypass of Linux ownership checks.
