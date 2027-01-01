# XC Win One preparation handoff — 2026-10-29

Preparation is in progress, not qualified inference. The RTX 3090 is waiting
for a replacement PSU. Do not remove WSL/Lima Win or enable fleet membership.
The OpenSpec change is `native-windows-inference`; 4/11 tasks are checked off
(platform foundations and the runbook). Runtime installation, complete model
staging and preparation deployment remain unchecked until their receipts pass.

## Verified in this takeover

- 17 tests passed on actual Windows; the portable run plus Linux owner-control
  regression tests passed (15 passed, 4 Windows-only skips).
- The Rust planner built with the shared Rust 1.95 toolchain under the actual
  SYSTEM SID, and its newly built extension loaded/unloaded a CPU managed unit.
- Three LocalService diagnostic services were installed, with automatic startup,
  private configuration, release/config digests, and registration disabled.
  The ASR service recovered with a new PID after forced termination.
- A pinned shared FFmpeg archive was hash-verified, executed on Windows and
  losslessly round-tripped PCM through FLAC. TorchAudio/TorchCodec integration
  checks are part of the still-pending modality verification.
- About 11.5 GB of cached ASR, aligner, VoxCPM and diarization artifacts were
  transferred over the LAN and every transferred file matched its source hash.
  Other model downloads remain separate from that transfer proof.
- WebRTC VAD built with MSVC and correctly classified silence on native Windows.

The native tests caught and fixed import-probe descendants surviving service
stop, the CLI probing `__main__`, and platform-dependent manifest ordering.
Model retries retain their saved pins without querying fresh upstream metadata
and reject conflicting explicit revisions.

## Existing handles — observe before starting anything

| Task | Role |
| --- | --- |
| `Harmony-Native-Inference-Complete` | Current durable continuation; resumes on startup, with bounded retries. |
| `Harmony-Native-Inference-Prepare` | Original installer, superseded after its failure; do not launch it again. |
| `Harmony-Native-Inference-Models` | Existing model downloader; the continuation waits for it before its own model verification. |

The current continuation uses `C:\harmony\inference\releases\source-e72de972879e`.
It corrected a native-pip failure caused by the obsolete `typing==3.10.0.0`
backport: `typing==3.7.4.3` was installed and checked on Python 3.12, which still
imports its own standard-library typing module. This is an installation fix,
not an inference result.

Source archives and older failure evidence are retained. The next-run source
pointer is `C:\harmony\inference\harmony-prepared-release.json`; also inspect the
scheduled task's actual action and the source recorded in `continuation.json`.

Read live state on the Windows host (`administrator@100.64.0.1`):

```powershell
Get-ScheduledTask Harmony-Native-Inference-Complete,Harmony-Native-Inference-Prepare,Harmony-Native-Inference-Models
Get-Content -Raw C:\harmony\inference\state\continuation.json
Get-Content C:\harmony\inference\state\prepare.log -Tail 40
Get-Content C:\harmony\inference\state\models-download.log -Tail 20
Get-ChildItem C:\harmony\inference\state\*-runtime-verification.json
```

The continuation waits for existing work and refuses matching leftover processes,
then installs the pinned environments, runs real import/codec/CPU component and
server-import checks, verifies models, and reinstalls diagnostic services. It
does not announce a GPU. A final receipt is written only when every diagnostic
service says `waiting-gpu` or `staged`, with `qualified=false` and launch disabled.

`state/preparation-receipt.json` is the eventual preparation receipt.
`state/continuation.json` is the authoritative current phase/error. The
[checked-in evidence snapshot](evidence/windows-inference-2026-10-29.json) is a
dated observation, not a live status endpoint. An old `prepare-failed.txt` alone
does not describe the current continuation.

## Remaining gates

Wait for real runtime/model receipts before checking off tasks 2.1–2.4 and 3.1.
After the PSU/card installation, real CUDA outputs, exact device identity,
VRAM/contention/eviction, Windows private owner-control and canonical activation,
cross-caller fleet admission, and machine reboot recovery remain required.
Automatic startup configuration and a service crash test do not close those gates.

See the [installation and qualification runbook](windows-inference.md).
