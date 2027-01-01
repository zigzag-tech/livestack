# Native Windows inference preparation

This is the `native-windows-inference` change, initially staged on `xc-win-1`.
The RTX 3090 cannot be installed until the replacement PSU arrives. Preparation
does not remove WSL, Docker workloads, or the separate Lima Win exit-node VM.

## What preparation proves

`livestack_node.windows_inference` supervises existing worker commands with
Windows Job Objects. Both runtime probes and inference children start suspended,
join a kill-on-close job, and then resume. Stopping during imports cancels the
probe and kills its descendants. A worker exit fails the service so SCM recovery
can restart it; it is not hidden by an internal retry loop.

The loopback-only diagnostic endpoint is `GET /health`. These states are distinct:

| State | Meaning |
| --- | --- |
| `software-error` | An interpreter, import, model receipt, or artifact is missing or invalid. |
| `waiting-gpu` | Required software and model files pass preflight, but CUDA is unavailable. |
| `staged` | CUDA and software pass preflight, but worker launch remains disabled. |
| `worker-running` | A child is alive; no inference qualification is implied. |
| `worker-exited` | A child ended; exit code is retained and service recovery owns retries. |

Every preparation response says `qualified: false`. This supervisor is not a
fleet activation path. It forces `LIVESTACK_REGISTER=0` and
`LIVESTACK_MESH_ENABLED=0`, including when inherited environment variables ask
for registration. Diagnostic services initially have `launch_enabled=false`.

## Install from complete source snapshots

Use Python 3.12, Rust/MSVC build tools, and complete Livestack, PolyASR, and
PolyTTS source snapshots. Livestack's root Cargo workspace also declares
`vault-interface` and `shared-wasm`; omitting them from a deployment bundle
prevents even a `shared-py` build. Keep source snapshots separate from mutable
environments, model caches, configuration, voices, and service state.
The shared Rust installation is under `C:\harmony\toolchains` by default
(`-Toolchains` selects its root). Preparation sets process-local `CARGO_HOME`
and `RUSTUP_HOME` so the SYSTEM task does not depend on an administrator's login
environment.

Run the following from an elevated PowerShell on Windows, with paths adjusted
to the actual source release:

```powershell
& C:\src\livestack\node-py\deploy\windows\prepare-inference.ps1 `
  -Source C:\src\livestack -AsrSource C:\src\polyasr -TtsSource C:\src\polytts
```

The three modality environments are separate. Torch 2.11.0, TorchAudio 2.11.0,
and TorchVision 0.26.0 use the `cu130` index, not `cu129`. Source-only Python
dependencies still need native build/import verification; a resolver result
does not establish installation success.

`requirements-{asr,tts,image}.lock.txt` pin the resolved Windows/Python 3.12
dependency sets. `pip check`, native imports and component tests must still pass
on Windows. The legacy WebRTC VAD C extension is built with MSVC and its declared
distribution is installed normally, so Resemblyzer's dependency is satisfied
without a `--no-deps` substitution. Its runtime needs the pinned setuptools.

Stage the archive pinned in `deploy/windows/ffmpeg.json` under
`downloads/<sha256>.zip` and run `install-ffmpeg.ps1`. TorchCodec needs a
[shared FFmpeg build](https://github.com/meta-pytorch/torchcodec#installing-torchcodec)
on Windows. The installer checks the archive bytes/hash and records the DLL
inventory. Only service/test process PATH values change; machine PATH does not.

`stage-models.ps1` installs the downloader into the separate control environment
and runs `stage-models.py`. Its input is `models.json`. Unpinned upstream refs
are resolved once and saved before download; subsequent retries retain the pin.
Each completed snapshot gets a file-size/SHA-256 inventory and a separate receipt.
Gated model failures remain errors, with other models processed independently.

Existing cached artifacts can be copied to `models/seeds/<name>/<revision>`.
Publish `models/seeds/source-manifest.json` only after the transfer succeeds;
each entry binds the revision and source file hashes. The downloader compares
the copied bytes against this manifest. Incomplete downloads remain in `models/hub`;
only completed snapshots are exposed through `models/runtime-hub`.

Configure the dedicated diagnostic services using `configure-inference.ps1`:

```powershell
& C:\src\livestack\node-py\deploy\windows\configure-inference.ps1 `
  -Release C:\releases\supervisor-<digest> -Source C:\src\livestack `
  -AsrSource C:\src\polyasr -TtsSource C:\src\polytts
```

`Release` is the directory containing `livestack_node`, not the repository root.
The control environment must exist at `C:\harmony\inference\venvs\control`.
The services run as LocalService, start automatically, and have SCM restart
actions. Configuration is private; LocalService can read it and modify only its
service state. `installation.json` records the release inventory/digest,
configuration digest, interpreter, service identity, and staging flags.

| Service | Diagnostic endpoint | Runtime |
| --- | --- | --- |
| `LivestackInference-asr` | `127.0.0.1:8811/health` | Qwen3-ASR Transformers, alignment and diarization dependencies |
| `LivestackInference-tts` | `127.0.0.1:8812/health` | Qwen TTS and VoxCPM PyTorch |
| `LivestackInference-image` | `127.0.0.1:8813/health` | Diffusers / Klein / bitsandbytes |

Inspect the host with `inspect-inference.ps1`. Read task result codes and current
health, not the mere existence of an old `prepare-failed.txt` or a download log.
Keep dependency installation, model staging, and inference evidence separate.

`complete-preparation.ps1 -SourceRoot <bundle-root>` is the durable continuation.
It waits for the existing installer and model task, refuses leftover matching
processes, runs the pinned installation and native smoke checks, verifies models,
and installs only diagnostic services. `state/continuation.json` records its
current phase or failure. A final `preparation-receipt.json` is written only when
every service reports `waiting-gpu` or `staged`, with qualification and launch
still disabled. Its scheduled task can resume after startup; it never performs
GPU/fleet activation.

## Verification before the card arrives

Run `tests/test_windows_inference.py` on Windows with the selected release on
`PYTHONPATH`. It covers memory fallback/unknown readings, missing dependencies,
missing models, forced registration disablement, real Job Object descendant
cleanup, cancellation during imports, the real console entrypoint, and child
exit propagation. Linux skips the real Windows cases.

Also verify the compiled `shared_py` planner with a CPU fixture that loads and
unloads a managed unit. That verifies the native extension and manager lifecycle,
not CUDA eviction. Check service stop/start and automatic crash recovery on only
the newly installed services. Automatic startup configuration and a successful
service restart do not prove recovery from a machine reboot.

Import the real modality servers in isolated test processes. A TTS import-only
smoke test can explicitly use `POLYTTS_ALLOW_CPU=1`; deployed GPU configuration
must not use that flag to substitute CPU synthesis for CUDA qualification.
Verify FFmpeg decode and the VAD/encoder separately from ASR output. Record exact
dependency versions and unresolved optional engines independently.

## After PSU and GPU installation

1. Check the NVIDIA driver, exact GPU model, actual device UUID and reported VRAM.
   Run `hardware-preflight.py` in a prepared modality environment. It exits 2
   before hardware is available. A successful run exercises real CUDA kernels
   and repeated allocation/release, but grants no inference or fleet qualification.
2. Bind worker configuration to the real device UUID and staged model revisions.
   Complete Windows private owner-control and canonical activation integration;
   the Linux Unix-socket ownership checks must not be bypassed or weakened.
3. Qualify ASR, alignment, diarization, Qwen/VoxCPM TTS, and image generation with
   real fixtures. Save input/output hashes, dependency/model versions, latency,
   allocated/reserved/device memory, and quality checks. Imports and nonempty
   downloads are not substitutes for these results.
4. Exercise cancellation, external GPU contention, repeated eviction/reload,
   authorized/unauthorized operator control, normal fleet admission from a
   second caller, and machine reboot recovery before enabling membership.

## Rollback

Stop only `LivestackInference-asr`, `LivestackInference-tts`, and
`LivestackInference-image`. Reinstall a previously recorded immutable supervisor
release/configuration with the staging flags retained. Keep model caches,
receipts, failure logs, WSL workloads, and Lima Win. Changes to shared Harmony
authority services require the normal fenced ZZOPS deployment path.
