# Worker pull-based self-update

Status: runbook. Module `livestack_node/workloads/self_update.py` (worker, pure stdlib, Python 3.9+),
`worker_releases.py` / `worker_release_routes.py` (authority + shared bundle helpers),
`self_update_platform.py` (Linux systemd-user, macOS launchd, Windows SCM switch backends).

Modeled on Benchday's daemon self-update: an authority publishes ONE desired worker release as an
Ed25519-signed manifest plus a content-addressed tarball; opted-in workers pull, verify signature +
sha256 + size, smoke-test in a fresh immutable staging dir with the stock interpreter, refuse to
interrupt a running attempt, switch their OS release pointer from a SEPARATE updater timer, verify
post-restart health, and automatically roll back on failed health.

Motivation: fleet workers otherwise sit on stale releases until someone SSHes them. Example class of
incident: `xc-win-1-native` on an Oct 2 release whose `input_cache.py` never evicted `retain=True`
entries, wedging all Windows release jobs while main had long fixed it (`b651c0a0`).

## Authority side

Routes live under `/v1/workloads/worker-releases/...` (authenticated with the normal Bearer principal):

| Route | Roles | Purpose |
|---|---|---|
| `GET .../worker-releases/current` | `worker`, `admin`, `rollout`, `caller` | Signed envelope `{alg: "ed25519", manifest, signature, public_key}`; `404 worker_release_not_published` before any publish. Constant size (~1 KB). |
| `GET .../worker-releases/pubkey` | same | `{"alg": "ed25519", "public_key": "<64 hex>"}` (for explicit pin lookup or TOFU opt-in). |
| `GET .../worker-releases/bundles/<sha256>` | same | Streams the tarball with exact `Content-Length` and `ETag` (chunked writes, `Connection: close`). Pruned bundle returns 404. |
| `GET .../worker-releases/worker-status[?worker=W]` | `worker` (own id only, `?worker=other` -> 403); `admin`/`rollout`/`caller` (`?worker=W`) | Bounded single-worker status `{registered, ready, connected, running, state, boot, seen, last_seen_age_s, labels}`: PK row read + one `count(*)` on that worker — O(1) independent of fleet size. |
| `POST .../worker-releases/publish?release=<name>&commit=<40hex>` | `admin` ONLY (`403` before reading body for others) | Streams raw tarball body (`Content-Length` required, no chunked encoding) into a temp file, validates and publishes. |

Manifest fields (`version: 1`): `release` (`livestack-<sha8>`), `commit` (40 lowercase hex), `content_hash`
(release tree hash, same algorithm as `scripts/build-worker-release.py`), `bundle_sha256`, `bundle_size`,
`bundle_url` (always relative `worker-releases/bundles/<bundle_sha256>`), `published_at`, optional `min_version`
(minimum self-update protocol version, currently 1). Workers REFUSE a manifest whose `bundle_url` is not its
content-addressed relative route, so a signed manifest can never redirect a worker's Bearer token to another host.

Signature: Ed25519 over `canonical_manifest_bytes(manifest)` = UTF-8 `json.dumps(manifest, sort_keys=True,
separators=(',', ':'), ensure_ascii=True)`. Signing uses `cryptography` on the authority (imported lazily — never
at module import). Verification uses `ed25519_pure.py`, pure stdlib RFC 8032 in extended coordinates (~20 ms per
verify), so stock macOS `/usr/bin/python3` with NO third-party packages verifies manifests.

Signing key: `<authority_state_dir>/authority-release-ed25519.pem` (PKCS#8 PEM, mode `0600`, generated on first
use or publish). Never log or print the private key. The `pubkey` subcommand and `/pubkey` route only ever output
the 64-hex public key.

Reading `current.json` from disk on every GET means publishing into a local authority state dir is picked up by
an already-running authority with NO authority restart. Deploying the authority code that serves these routes
is a normal authority release and follows `authority-principal-reload.md` (never bounce a busy shared authority).

### Bounded storage and work bounds (all enforced in code)

| Bound | Value / config | Enforcer |
|---|---|---|
| Stored release bundles | `MAX_STORED_BUNDLES = 3` default; authority config `worker_releases_max_bundles` (int 1..10, ceiling `MAX_BUNDLES_LIMIT = 10`, startup-only, restart-only change) | `ReleaseStore._prune_locked` after every publish + `ReleaseStore.prune()`. Active bundle is NEVER pruned (even with the oldest mtime). Count-based, actively enforced. |
| Tarball size | `MAX_BUNDLE_BYTES = 128 MiB` | Refused with 413/400 at publish AND worker download (before and during read). |
| Uncompressed extracted size / file count | `MAX_EXTRACTED_BYTES = 1 GiB`, `MAX_BUNDLE_FILES = 50,000` | `inspect_tarball` and `extract_release_tarball` (decompression-bomb guard, in addition to signed sha256+size). |
| Canonical manifest JSON | `MAX_MANIFEST_BYTES = 8192` bytes | `canonical_manifest_bytes` / `validate_manifest`. |
| Worker `self-update-state.json` | <= 64 KiB (`MAX_STATE_BYTES`), `history` <= 20 entries, `rejected` commits <= 32, strings truncated | `StateStore.save` trims and verifies serialized size before atomic write. Corrupt or oversized existing state fails closed (`state_file_unreadable...`) and is never overwritten with guessed defaults. |
| Local release dirs on worker | Keep active + previous (rollback) + at most 1 more (`MAX_LOCAL_RELEASES = 3`); <= 16 deletions per run (`MAX_PRUNE_PER_RUN`) | `SelfUpdater._prune_releases` after a verified successful switch. Never deletes active, current effective PYTHONPATH release, or previous dir; only direct non-symlink `livestack-*` dirs inside `releases_dir`. Stale `.stage-*` dirs (>24 h) cleaned <= 16/run. |
| Switch backups on worker | Keep last 2 backup dirs (`KEEP_BACKUPS = 2`) | `SelfUpdater._prune_backups` after successful switch. Receipts in `state.json` hold file paths, never large blobs. |
| Leftover publisher temp uploads | `.tmp-upload-*` and `.store-*` older than 1 h removed (<= 32 per publish) | `ReleaseStore._prune_locked`. |

## Publishing a release

Build (if needed) and publish in one command with `node-py/scripts/publish-worker-release.py`:

```bash
# On the authority host: build commit into a release dir, build deterministic tarball, sign, persist locally.
# Atomic rename + flock on worker-releases/publish.lock; running authority serves it on the next GET.
node-py/scripts/publish-worker-release.py --commit origin/main \
    --out-root ~/.local/share/livestack-workload-releases \
    --state-dir /path/to/authority-state-dir

# Or publish an already built release dir (must be named livestack-<sha8> and built by build-worker-release.py):
node-py/scripts/publish-worker-release.py \
    --release-dir ~/.local/share/livestack-workload-releases/livestack-<sha8> \
    --state-dir /path/to/authority-state-dir

# Or publish from a build host over HTTP(S) to the authority (admin token via file or LIVESTACK_ADMIN_TOKEN, never argv):
LIVESTACK_ADMIN_TOKEN=... node-py/scripts/publish-worker-release.py \
    --release-dir ~/.local/share/livestack-workload-releases/livestack-<sha8> \
    --authority http://authority-host:8802

# Print the public key hex to pin into workers:
node-py/scripts/publish-worker-release.py --state-dir /path/to/authority-state-dir --show-pubkey
# Equivalent module CLI: python3 -m livestack_node.workloads.worker_releases pubkey --state-dir <dir>
```

The tarball is **deterministic** (sorted entries, `mtime=0`, `uid/gid=0`, `mode=0644`, fixed gzip `mtime=0`),
containing only regular files under `node-py/` (`livestack_node/**`, `LICENSE`, `RELEASE.json`). Before signing,
`ReleaseStore` verifies the tarball's member hashes match `RELEASE.json`'s `content_hash` and the source tree's
on-disk `content_hash`, and `RELEASE.json`'s commit matches the requested commit. Only then is it stored as
`worker-releases/bundles/<sha256>.tar.gz`, `current.json` atomically replaced (`os.replace` after fsync), and older
non-active bundles pruned.

Bundles are pure-Python source — one bundle serves Linux, macOS and Windows workers alike.

## Worker configuration (`self_update` block in worker.json)

Self-update is **opt-in per worker**: absent or `"enabled": false` is a clean `{"outcome": "disabled"}` exit 0.

| Key | Default | Notes |
|---|---|---|
| `enabled` | `false` | Master switch (plus optional `kill_file` path; existing file disables). |
| `update_pubkey` | unset | 64-hex pinned authority release Ed25519 public key. Recommended. Also `update_pubkey_file` path. |
| `trust_on_first_use` | `false` | When true AND no pin exists yet, fetch `/pubkey`, persist `<state_dir>/self-update-pubkey` (0600) and pin it forever. Default fail closed with `pubkey_not_pinned`. |
| `unit` | `livestack-workload-worker.service` (or `systemd_unit` / `LIVESTACK_WORKER_UNIT`) | Linux systemd user unit name (`unit_dir` overrides `~/.config/systemd/user`). |
| `launchd_label`, `plist` | plist defaults to `~/Library/LaunchAgents/<label>.plist` | macOS LaunchAgent label and plist path. |
| `service_name` | `LivestackWorkloadWorker` | Windows SCM service name. |
| `verifier_service_name` | `LivestackCompilationVerifier` | Windows ONLY: SCM service name of the compilation verifier sharing the worker's release `PYTHONPATH`. Co-switched when installed; `null` or `""` disables co-switch. Non-1060 `sc.exe query` errors fail closed (never silently skip an unqueriable verifier). |
| `releases_dir` | parent of current release dir (or `~/.local/share/livestack-workload-releases` / `C:\yakgrid\releases`) | Where new immutable `livestack-<sha8>` dirs and `.stage-*` dirs live (always same filesystem). |
| `override_reconciler` | `false` | Linux: if `<unit>.service.d/~rollout-release.conf` exists, self-update defers `reconciler_managed` unless true. |
| `health_timeout_seconds` | `180` (5..3600) | Post-switch health budget before automatic rollback. |
| `rollback_health_timeout_seconds` | `90` (5..1800) | Budget to confirm rolled-back service healthy again. |
| `retry_after_seconds` | `3600` | Backoff before retrying a release commit that failed smoke or post-switch health (`--force` overrides). |
| `health_poll_seconds` | `2` | Poll interval inside health checks. |
| `interval_seconds` | `900` | `--daemon` loop sleep (clamped 60..86400 s). |
| `smoke_timeout_seconds` / `download_timeout_seconds` / `http_timeout_seconds` | `60` / `900` / `60` | Bounds on smoke subprocess and download wall time / per-read socket timeout. |

Pin semantics (never silently change a trust anchor):
- Pinned key comes from `update_pubkey`/`update_pubkey_file` or `<state_dir>/self-update-pubkey`.
- Config key and existing pin file differing -> `pubkey_pin_mismatch` (fails closed).
- Envelope `public_key` must equal the pinned key AND `ed25519_pure.verify` over canonical manifest bytes must pass
  (also covers wrong-key signatures, non-canonical `S`, malformed points). `--check` verifies signature with
  `persist=False` and never writes a pin file.

### Command line and exit codes

```bash
python3 -m livestack_node.workloads.self_update --config <worker.json> --check
python3 -m livestack_node.workloads.self_update --config <worker.json> --once [--force]
python3 -m livestack_node.workloads.self_update --config <worker.json> --daemon
```

- `--check`: read-only report `{outcome: "update_available"|"up_to_date"|"no_release_published", current_*, desired_*}`.
  Exit 0 on a completed check (even when update is available); non-zero on fetch/signature/pin failure.
- `--once` exit 0 on `updated`, `up_to_date`, `deferred` (explicit `deferred` field: `worker_busy`,
  `idle_unknown_authority_unreachable`, `lock_held`, `reconciler_managed`, `host_fenced`, `host_fence_unknown`,
  `release_recently_failed`), `disabled`,
  `no_release_published`. Non-zero (1) on `failed` (download/hash/smoke/verify errors raise and log) and on
  `rolled_back` / `rollback_failed`. Config errors exit 2. Worker token is never printed and never written to
  `state.json` or logs; `test_worker_self_update.py` asserts this.

## Never interrupting a running attempt (and why no self-drain)

Before doing heavy work AND again immediately before switching, self-update requires BOTH:
1. `<state_dir>/active.json` (the worker's own process-locked journal, `supervision.py`) absent — the same check
   `host_release.py` and `windows-worker.md` use; AND
2. When the authority `worker-status` endpoint is available, `running == 0` and `state != 'running'`. If the
   authority cannot be reached (and endpoint is not a known legacy 404/403), idle is UNKNOWN and self-update
   defers `idle_unknown_authority_unreachable` — never treating unknown as idle.

If busy, self-update logs, records `last_deferred: "worker_busy"` in `state.json`, and returns exit 0 with
`{"outcome": "deferred", "deferred": "worker_busy"}`.

It never calls the claims drain API: `rollout_routes.py` only authorizes `admin` or `rollout` principals for
`POST claims/<worker>/drain`, so a worker's own principal gets 403 (self-update only issues GETs with its worker
token — asserted in tests). For workers that are busy often, the operator can drain with an expiry via the
rollout CLI/claims API; self-update then switches at the next idle tick, and the reconciler/worker own re-enable
semantics. `worker.lock` is NOT used as a busy signal because the worker holds it for its whole process lifetime.

## Verified staging, lock, switch, health and rollback

1. **Lock**: `<state_dir>/self-update.lock` created `O_CREAT|O_EXCL` with `{pid, at}`. Live owner PID -> defer
   `lock_held` (never steal). Dead owner PID -> log and steal immediately (`os.kill(pid, 0)` + `/proc/<pid>/stat`
   zombie check on POSIX; `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` + `GetExitCodeProcess` on Windows —
   never `os.kill(pid, 0)` on Windows, which terminates processes). Ownerless/corrupt lock stolen only after
   `lock_ownerless_stale_seconds` (default 1800 s), and only after re-checking inode identity before unlink.
2. **Download verify**: streamed to `<state_dir>/self-update-tmp/bundle-<pid>.tar.gz` (deleted in `finally`),
   checked for exact `Content-Length` header (if present), exact byte count == `bundle_size` (aborts immediately
   on excess bytes), and exact sha256 == `bundle_sha256` BEFORE opening as tar.
3. **Safe extract + hash**: manual member-by-member extraction (no `tarfile.extractall(filter=...)` — stock macOS
   Xcode Python 3.9.6 predates `filter=`). Every member path must be a relative `node-py/...` path with no `..`,
   no backslashes, no drive letters and no leading `/`; symlinks, hardlinks, devices and FIFOs are all refused;
   target `.resolve()` must stay inside staging root. Extracted `RELEASE.json` commit and on-disk
   `content_hash` must match the signed manifest (`tree_content_hash` from `host_release.py`).
4. **Smoke before switch**: runs `[python, "-B", "-c", SMOKE_CODE, <staging>/node-py/livestack_node]` with
   `PYTHONPATH=<staging>/node-py` and `PYTHONDONTWRITEBYTECODE=1` (cwd = staging). Imports
   `livestack_node.workloads.worker` and `livestack_node.workloads.input_cache` and asserts `livestack_node.__file__`
   is inside the staged `node-py` path. On failure: staging deleted, bounded failure state saved, commit added to
   `rejected` backoff, non-zero exit — service pointer and process NEVER touched. No `.pyc`/`__pycache__` written
   into release dirs.
5. **Atomic rename**: `.stage-...` renamed to `<releases_dir>/livestack-<sha8>` (same filesystem). If final dir
   already exists with different commit/hash -> refuse (`release_dir_exists_with_other_content`), never overwrite.
6. **Durable pending receipt before restart**: `backend.prepare` stages pointer changes + backups; then
   `state.json` (with `pending` receipt) is saved BEFORE `backend.restart()`. If the updater is killed mid-verify,
   the next tick sees `state.pending` and resumes health verification (and rolls back if it fails).
7. **Health verification**: polls up to `health_timeout_seconds` for local service health AND (when endpoint
   supported) authority `worker-status` (`registered`, `ready`, `connected`, `last_seen_age_s <= 90`, and
   `labels.release` matching target when reported). Workers built from this change report `labels.release` and
   `labels.release_commit` from `RELEASE.json` automatically (`worker.release_labels`, ordinary `labels` field —
   accepted by older authorities too; never overrides an operator's static label). Once health passes, `pending: None`
   and the success outcome are **persisted to `state.json` BEFORE any cleanup**. Pruning is strictly best-effort
   and non-fatal: read-only release dirs (`chmod -R a-w`, e.g. `0555` dirs / `0444` files) get a Python 3.9 `onerror`
   handler that chmods the parent directory (`0755`) and entry (`0755` dir / `0644` file) and retries once; stubborn
   dirs or `OSError` during removal log a bounded `logging.warning` naming the path and continue with remaining
   candidates within `MAX_PRUNE_PER_RUN` (result `pruned` lists only dirs actually removed). A release in the
   `PYTHONPATH` of any running process is kept too (Linux): workers on one host share the release root but update
   separately, so another worker may still run it. A failed prune never
   leaves `pending` set or causes a successful update to re-enter `_finish_pending` or fail. On the CLI, uncaught
   update/CLI exceptions write the full stack trace to **stderr** (each line capped at 200 chars; 3-arg
   `traceback.format_exception`) before printing compact single-line JSON on stdout, so operators see the exact
   failing frame instead of only a short error string.
8. **Rollback**: on failed health, restore previous pointer (drop-in bytes/absence, plist backup, registry
   `Environment` + config JSON backup), restart again, verify rollback service health within
   `rollback_health_timeout_seconds`, record `last_outcome: "rolled_back"` (or `"rollback_failed"` +
   `"needs_operator": true` + `logging.critical`), clear `pending`, add failed commit to `rejected`, exit 1.

### Switch topologies

| OS / service manager | Pointer changed | Restart mechanism | Why updater survives |
|---|---|---|---|
| Linux user systemd | `<unit>.service.d/~self-update-release.conf` with `Environment=PYTHONPATH=<new>/node-py[:other existing non-node-py entries]` | `systemctl --user daemon-reload` + `systemctl --user restart <unit>` | Runs from separate `livestack-worker-self-update.service` timer unit, not the worker unit. |
| macOS launchd | `EnvironmentVariables.PYTHONPATH` in worker plist via `plistlib` (plist backed up first, mode kept) | `launchctl bootout gui/<uid>/<label>` then `launchctl bootstrap gui/<uid> <plist>` (never `kickstart`, which reuses cached plist) | Runs from separate `io.livestack.worker-self-update` LaunchAgent. |
| Windows SCM | BOTH the worker service and (when installed and enabled) `LivestackCompilationVerifier`: `HKLM\SYSTEM\CurrentControlSet\Services\<service>\Environment` `REG_MULTI_SZ` `PYTHONPATH=...` via `winreg` (preserves `PYTHONDONTWRITEBYTECODE=1` etc.) + worker config JSON `yakgrid.probe.v1` argv release prefix and `labels.release` (config backed up first, mode kept). Verifier JSON config (journal/pipe/token) is NEVER read or modified. | Ordered: `sc.exe stop` worker (poll until `STOPPED`) -> stop verifier (poll until `STOPPED`) -> `start` verifier (poll until `RUNNING`) -> `start` worker (poll until `RUNNING`). A non-1062/timeout stop failure raises rather than starting over a running worker. | Runs from separate Scheduled Task as `SYSTEM` (`install-windows-task.ps1`), outside the SCM service process. |

#### Linux drop-in naming and reconciler interaction

`~` is ASCII 126, so `~self-update-release.conf` sorts after every `zz-...` drop-in (e.g. `zz-...-release-current.conf`),
after `70-handler-release-registry.conf`, and after the reconciler's `~rollout-release.conf` (`s` > `r` in ASCII).
If self-update instead used `zz-self-update-release.conf`, the reconciler's `~rollout-release.conf` would silently
override it (`~` > `z`) and self-update's `props` check would fight it.

To avoid fighting reconciler-managed fleets:
- By default, if `~rollout-release.conf` exists self-update defers with `deferred: "reconciler_managed"`.
- Only set `override_reconciler: true` on a worker you are deliberately taking out of reconciler unit control
  (self-update's `~self-update-release.conf` then wins by ASCII order).
- When handing a worker BACK to the reconciler, set `self_update.enabled: false` AND delete
  `~self-update-release.conf` (then `systemctl --user daemon-reload`) — otherwise self-update's higher-sorting
  drop-in would keep pointing at the last self-update release while the reconciler writes `~rollout-release.conf`.

### Windows verifier co-switch, launch-contract match, and ACLs

`LivestackWorkloadWorker` and `LivestackCompilationVerifier` BOTH run code from `PYTHONPATH`. If the
worker moved to a new release while the verifier stayed on an old release, their launch-contract modules
(`launch_contract`, `launch_verifier`, `launch_guard`, `compilation_policy`, `windows_proc`) can differ and
refuse compilation launches. When `verifier_service_name` (default `LivestackCompilationVerifier`) names an
installed service, self-update therefore:

1. Stages both services' `Environment` `REG_MULTI_SZ` `PYTHONPATH` changes (preserving other entries such as
   `PYTHONDONTWRITEBYTECODE=1`) and backs up BOTH services' previous `Environment` lists to disk before restart.
   Verifier JSON config (journal, pipe, tokens) is untouched. If any registry/config write fails mid-prepare,
   all three previous states (worker env, verifier env, worker config) are restored before raising.
2. Restarts in strict order **stop worker -> stop verifier -> start verifier -> start worker** (and the same
   order on rollback restart). `local_healthy` requires BOTH services `RUNNING` AND both registry `PYTHONPATH`
   values matching the target `node-py`, so a verifier-only failure times out health and triggers rollback
   (restoring BOTH `PYTHONPATH` values and the worker config backup and restarting both). Rollback health also
   checks both services.
3. Verifier co-switch is skipped only when `verifier_service_name` is `null`/`""` or `sc.exe query` reports the
   service is not installed (exit `1060` / `does not exist`). A non-1060 query failure raises `PlatformError`
   and aborts the switch rather than silently leaving a verifier on a mismatched release.

**Windows staging ACLs:** both the `.stage-livestack-<sha8>-<pid>` directory and the final
`livestack-<sha8>` directory are direct children of `releases_dir` — which defaults to the parent of the
current release's `node-py` (`C:\yakgrid\releases`) — never inside worker `state_dir` or `C:\ProgramData\livestack`.
They therefore inherit the release store's DACL (`install-worker.ps1` grants the worker service account
`(OI)(CI)RX` on that parent directory, and Python's `os.chmod` on Windows only touches the read-only bit, not
DACLs). Staging is renamed on the same filesystem inside `releases_dir`, so the service account inherits RX
read access. If a custom `releases_dir` is configured it MUST likewise grant the worker service account RX.
As a final guard, post-restart health requires the worker `ready` on the authority: an unreadable release
fails health and rolls back to the previous release.

**`<state_dir>/handler-releases` ACL and Windows directory fsync (fixed root causes):**
- On Windows `os.open(directory, ...)` fails with `PermissionError` (EACCES) regardless of ACL. A previous
  unguarded `os.open(self.root, os.O_RDONLY)` in `HandlerPackageStore.commit_pointer` failed every handler
  registry sync on `xc-win-1-native` until `SustainedWorkerFault` killed the worker (604 s restart loop).
  All worker directory-fsync sites now call `fsutil.fsync_dir(path)` (`workloads/fsutil.py`), which is a
  no-op when `os.name == 'nt'` (NTFS journals the rename — same rule as `input_cache` and `WorkerJournal`).
- `HandlerPackageStore`'s privacy check (`_private_directory`) only rejects ACEs of UNTRUSTED SIDs, so a
  `handler-releases` DACL granting rights ONLY to `SYSTEM` and `Administrators` (no ACE for `yakgrid-worker`,
  created by an admin pre-creation with non-inherited ACL) passed privacy validation and then failed every
  write. `HandlerPackageStore.__init__` now ALSO runs an effective read/write probe (list directory entries +
  create/remove a `.store-access-probe-<pid>` file) and refuses startup with a named
  `WorkloadError('handler_registry_directory_not_writable_by_service_account: <path>')` instead of looping
  `SustainedWorkerFault` mid-job. `install-worker.ps1` now explicitly creates and `Lock`s `handler-releases`
  with `'M'` (`SYSTEM`/`Administrators` Full, service account `Modify`, `(OI)(CI)` inheritance) and runs
  `icacls /reset /t /c` so stale non-inherited child package ACLs re-inherit.
- Operator fix on an already-affected Windows host (or re-run `install-worker.ps1`, which now sets it):
  `icacls "C:\yakgrid\state\<worker>\handler-releases" /reset /t /c` (re-inherits the parent `state` DACL that
  grants the service account `Modify`), then `sc.exe start LivestackWorkloadWorker`.

Self-update replaces only the `<release>/node-py` entry and preserves other `PYTHONPATH` components outside it
(such as a standalone vendored deps path). It does NOT copy `node-py/_deps` from an old release: releases after
`70a11344` import only stdlib on worker startup (`worker-release-rollout.md`), so Macs run the plain
`livestack-<sha8>` release under stock Python 3.9 without `_deps`.

## Enrolling hosts

Run `--check` first after adding the `self_update` block (and `update_pubkey`) to worker.json. Enrolment never
modifies the worker's own service/plist/config (Windows config JSON is only touched later at switch time).

### Linux (systemd user timer)

```bash
bash node-py/deploy/self-update/install-self-update.sh \
    --config ~/.config/livestack-workloads/worker.json --systemd
# Preview without loading anything: add --dry-run
systemctl --user list-timers livestack-worker-self-update.timer
journalctl --user -u livestack-worker-self-update -n 50
```

Timer: `OnBootSec=7min`, `OnUnitActiveSec=15min`, `RandomizedDelaySec=180s` (spreads fleet pull load). The unit runs
`self-update-launcher.py` from `~/.local/libexec/livestack-self-update/` — a stable path outside release dirs that
resolves the current service's release PYTHONPATH (so pruning old release dirs never breaks the timer). You can
also run `python3 -m livestack_node.workloads.self_update --config ... --daemon` as your own service if preferred.

### macOS (launchd LaunchAgent, stock `/usr/bin/python3`)

```bash
# In worker.json self_update: {"enabled": true, "update_pubkey": "<hex>", "launchd_label": "io.livestack.yakgrid-worker.node-b-apple", "plist": "..."}
bash node-py/deploy/self-update/install-self-update.sh \
    --config /path/to/worker.json --launchd --python /usr/bin/python3
# Uses label io.livestack.worker-self-update by default (separate from the worker's own label).
```

### Windows native (Scheduled Task as SYSTEM)

From an elevated Windows PowerShell 5.1 console on the worker host:

```powershell
powershell -ExecutionPolicy Bypass -File node-py\deploy\self-update\install-windows-task.ps1 `
    -Config C:\yakgrid\config\xc-win-1-native.json -Python 'C:\Program Files\Python312\python.exe' -RunNow
Get-ScheduledTaskInfo -TaskName LivestackWorkerSelfUpdate
```

The task XML has `<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>` and a boot trigger repeating every
`IntervalMinutes` (default 15, no Duration = indefinite). `SYSTEM` can write the service's HKLM `Environment`
value and ACL'd config JSON. `C:\yakgrid\self-update\self-update-launcher.py` holds the stable entry point.

## Known limitations

- The authority must be running code containing `worker_releases` routes (deploy during an idle window per
  `authority-principal-reload.md`) before workers can pull. Legacy authorities without `worker-status` (404/403)
  fall back to local service health only, and manifest/bundle routes must still exist for pull to work at all.
- Target releases built before `worker.release_labels` was added may not report `labels.release`; post-switch
  health then relies on local service active + changed MainPID (Linux) + fresh `worker-status` ready/connected.
- Self-update does not drain workers via claims (worker principal is not allowed to) — use claims drain from the
  operator side for workers that never go naturally idle. On Linux, `respect_device_fences` (default true) checks
  `host_release.device_fences` before switching and defers with `host_fenced` or `host_fence_unknown` (never treats
  an unreadable broker state as clear; `no_broker` on hosts without a hostd unit is clear).
- Root-owned compilation verifier SDKs (`/opt/livestack-compilation/verifier-sdk-*`) are NOT updated by worker
  self-update: check `build-worker-release.py verifier-drift` in the same change window when launch-contract
  modules change (see `worker-release-rollout.md`).
- `worker_releases_max_bundles` is a startup config key (not SIGHUP-reloadable); retention count changes apply on
  next authority start. Rollback health requires local service health; if BOTH the new release and its rollback
  fail to run, self-update reports `rollback_failed` + `needs_operator` loudly rather than looping restarts.
