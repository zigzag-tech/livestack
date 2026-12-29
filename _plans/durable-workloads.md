# Durable Harmony workloads

Status: implementing; companion integration proposal is Benchday
`openspec/changes/harmony-build-test-capacity`. Approved 2026-09-08.

Harmony owns generic workload admission, resource claims and attempt execution.
Benchday owns E2E selection/verdicts and release stage dependencies/signing policy.
The workload service is separate from inference admission: it never converts an
exception into permission and never invokes GPU load/evict actions.

The service persists jobs, attempts, workers and claims in SQLite WAL. Submission
is principal-scoped and idempotent. Admission takes an immediate transaction,
reuses `fleet_scheduler.schedule`, and persists the attempt before returning it.
An optional bounded integer priority orders queued jobs descending; equal
priorities remain FIFO, legacy requests omit the field and behave as priority
zero, and active attempts are never preempted.
All worker kinds on a physical host share the resource budget. A worker reports
both configured capacity and measured headroom; absent dimensions cannot grant.

Admission and execution are separate quantities. `need` is the execution cap the
worker applies to the attempt's cgroup (`CPUQuota`, `MemoryMax`). The optional
`admit` vector is what must be free before the work starts; placement fits and
reserves on it, so admitted vectors on a host always sum within capacity while
execution caps may oversubscribe it. `admit` may not exceed `need` in any
dimension nor name a dimension `need` omits, and omitting it submits `need` as
both -- byte-identical to every request written before the field existed.

Without that separation a job is silently unschedulable on any host whose whole
capacity equals its `need`, because reported headroom is measured, not nominal:
CPU headroom is `online CPU - loadavg`, which is strictly below the core count at
any nonzero load. A 6.0-CPU job therefore never fits a six-core worker even when
that worker is 98% idle. The rule is general -- **an admission vector must be
strictly below a candidate host's capacity in every dimension, or that host is
permanently excluded rather than merely busy** -- and it is invisible in a
refusal, which reports `insufficient shared host resources` exactly as a
transiently loaded host does.
Workers are authenticated, handlers are installed/allowlisted, and job payloads
cannot supply shell commands. Every attempt carries a fence and input digest.

Restart marks workers unready until reconciliation. Expired claims fence results
but retain capacity until the worker confirms cleanup or stays silent for longer
than cleanup_seconds. The obligation survives a released charge. A disconnected
host cannot receive another attempt; another host can retry infrastructure work.
Product failure is terminal. Worker-owned heartbeats outlive caller sessions.

A configured GitHub Actions provider runs selected handlers as the same durable,
fenced workload attempt; GitHub does not own admission or completion. The iOS
release runner reaches the private authority through the fixed HTTPS edge relay
and outbound SSH tunnel. It does not join Headscale. The authority uses its
existing local GitHub CLI credential for dispatch, while OIDC and a single-use
worker token authorize the runner. Provider configuration and rollout checks
are in `_plans/github-remote-workloads.md`.

Source objects are SHA-256 addressed. A worker verifies them before extraction
into a private source root and writes only to separate output state. Dependencies,
submodules, modes and dirty source provenance belong in the manifest; development
checkout symlinks and secrets do not. Content and log stores enforce byte limits.
On a cache miss, a worker may invoke one fixed installed regional-mirror fetcher
from trusted worker configuration. The fetcher receives only the validated digest
and a private staging path; its output is byte-capped, SHA-256 verified, fsynced,
and atomically installed. Failure falls back to the attempt-scoped authority path.
Jobs cannot select the program, credentials, or mirror endpoint.
After each object is accepted by the authority CAS, the authority or uploading
worker may invoke one fixed installed regional-mirror uploader with the verified
digest and private artifact path. The source is checked before and after the
call; mirror failure is reported but does not replace the canonical CAS result
or retry a completed job. The mirror is a reconstructible cache with its own
configured retention bound, and downstream workers retain the authenticated
authority fallback. Authority-side upload keeps regional write credentials off
ordinary workers. The authority acknowledges verified whole and final resumable
PUTs as soon as the canonical object is durable, then attempts the mirror copy.
Partial chunks and status reads never trigger a mirror copy.

An accepted absolute job deadline is also an authority-side lifetime bound. A
queued job becomes `expired` when that time passes. A running job becomes
`expired`, its attempt enters fenced cleanup, and its worker cannot advertise
ready again until it proves the owned process stopped. Heartbeats never extend
the job deadline, and late completion cannot revive the terminal job.

Bounds: 1,000 active jobs; 10,000 retained terminal jobs or 14 days; 3 attempts/job;
128 workers; 32 active claims/worker; 64 KiB job/result records. Cleanup runs during
transactions and periodic service sweeps. Referenced input remains pinned; hard
caps reject new admission if nothing can be reclaimed. Retention exemptions are
honored. Unconfigured destructive retention disables deletion, not admission caps.
Service logs use rotation; SQLite WAL checkpoints constrain journal growth.

Headroom and tiers (openspec `storage-headroom-admission`; `node-py/docs/storage-headroom.md`):
the content store's absolute `blob_limits.max_bytes` is no longer the whole story. With
`storage_bounds` configured the effective bound is `min(max_bytes, capacity_fraction x filesystem)`
and new bytes are refused (HTTP 507 `storage_headroom`) when the filesystem would drop below a
free-space floor, after one bounded GC pass per refresh window that deletes only unreferenced
objects at least an hour old. `retention_tiers` sets terminal-job windows per outcome (failed
may outlive succeeded) and a `{keep_newest, ttl_seconds}` rule per reference owner/prefix;
references matched by no rule are reported as `unbounded_references`. Absent sections keep the
flat behaviour above exactly.

Rollout: isolated store/process failure tests, two real supervised workers, remote
E2E, then release stages. Win One is WSL Ubuntu via SSH port 2222 for provisioning;
normal worker traffic is outbound HTTP, with no caller-owned SSH session.

## Execution foundation evidence (2026-09-08)

The Linux/WSL executor uses a deterministic per-attempt systemd user service,
with cgroup CPUQuota, MemoryMax, MemorySwapMax=0 and TasksMax. A singleton worker
journal is fsynced before launch; recovery stops the owned unit and verifies its
cgroup is empty before reporting cleanup. The installed wrapper drains command
output into two rotating files (8 MiB each by default). Execution descriptors
and the single active journal are capped at 64 KiB.

Worker-owned heartbeats return a relative lease duration. The worker subtracts
the full request round trip and a stop margin using its monotonic clock, avoiding
cross-host wall-clock assumptions. The wrapper checks the local deadline every
100 ms; it exits on expiration and systemd stops descendants. Renewals therefore
do not depend on the submitting terminal, and a dead supervisor cannot renew a
job indefinitely. Returning workers must acknowledge pending cleanup before claiming again.

Real local HTTP/SQLite/systemd tests cover caller disconnect, continued renewal,
cancellation, stale fencing, restart cleanup, resource limits and bounded output.
The same cgroup CPU/RAM/process, journal-restart, lease-expiry/descendant and log
probes passed on node-c WSL through ubuntu@100.64.200.1:2222. The render container
was left running. This is foundation evidence, not worker enrollment: Docker
container ownership, filesystem bounds, the persistent worker service and product
adapters are still required before production handlers may be advertised.

Every Linux systemd attempt also sets `PrivateTmp=yes`, giving its process tree
private writable `/tmp` and `/var/tmp` mounts without changing the backend's
`NoNewPrivileges` policy, cgroup limits, or explicit attempt input/output paths.
Runtime-only attempts use the systemd user manager. An admitted compilation
assignment uses the system manager as the worker UID/GID so the root verifier
continues to see its root-owned host registry as UID 0; no user-manager fallback
is allowed. This lets restricted handlers create temporary runtime paths such
as `/tmp/.X11-unix` without changing host mounts. A real systemd integration test
checks both private paths, the host-visible absence of unique marker files, and
`NoNewPrivs: 1`; the focused supervision file passed 13 tests on
`node-l` (2026-10-08, Python 3.13.15, real systemd user unit/cgroup
v2). Rollout to the enrolled WSL worker and the dependent Benchday gate remain
open.

Completion results may name up to 128 artifacts as `{name, digest, size}`.
The completion transaction verifies each object is ready, owned by the job's
principal and has the declared size, and rejects duplicate names. Retention
protects output references from every attempt, including infrastructure attempts
preceding a successful retry. Job retention and its explicit exemptions control
when these references can be released. The blob sweep materializes this bounded
reference set once per sweep. Real SQLite/blob tests verify both preservation
and eventual removal, and reject missing, foreign and mismatched artifacts.

A `succeeded` completion is accepted only with a supervisor receipt containing
integer `exit_code: 0` and explicit integer zero values for both
`resources.oom_kill` and `resources.pids_max_events`. WorkloadStore persists the
receipt evidence with attribution `workload`, reason `handler_exit_code_zero`,
and a typed success cause. Ordinary job reads, the authority's `done` partial,
and the hash-bound owner-scoped result manifest use the same receipt classifier
and expose the same attribution and reason. A legacy success without a complete
receipt remains attributed `unknown` with reason `success_evidence_unavailable`;
its stored state does not prove a clean exit.

The native worker now polls independently, measures RAM/CPU/disk headroom,
downloads and verifies the assigned source, launches an installed handler,
uploads bounded logs and declared artifacts, and acknowledges completion only
after cgroup cleanup. Its durable journal replays an ambiguous completion or
reconciles an interrupted attempt after restart. Observe-only reports capacity
without claiming jobs. Native execution does not yet advertise Docker handlers.

## Current: independently released workload handlers (initial E2E rollout, 2026-10-04)

The paired `harmony-handler-release-registry` and
`harmony-handler-hot-activation` changes add immutable command-handler packages
to the existing workload boundary. They keep scheduling, leases, process
supervision, artifact transfer, and cleanup in the authority and worker. They do
not hot-import Python into either long-lived process. A compatible release for
an already authorized logical handler can become the default without restarting
the authority or worker; a new handler ID, installed runtime, execution backend,
or contract major remains a guarded core/configuration rollout.

An operator configures `handler_release_policy` on the authority with a policy
revision and, per existing handler ID, allowlisted `runtime_ids` and `backends`.
The worker separately maps runtime IDs to installed executable paths and keeps
its existing per-handler resource/backend policy. A release manifest can select
only one of those installed runtimes and backends. It cannot grant signing,
compilation, host, network, credential, or resource privileges.

Build a bundle with `scripts/build-handler-bundle.mjs`. Use the private operator
config with the release CLI:

```sh
python -m livestack_node.workloads.handler_release_cli --config <operator.json> status
python -m livestack_node.workloads.handler_release_cli --config <operator.json> \
  stage --bundle <bundle-dir> --handler <existing-handler-id>
python -m livestack_node.workloads.handler_release_cli --config <operator.json> \
  activate --handler <existing-handler-id> --digest <release-digest> \
  --expected-generation <observed-generation>
python -m livestack_node.workloads.handler_release_cli --config <operator.json> \
  rollback --handler <existing-handler-id> --digest <retained-release-digest> \
  --expected-generation <observed-generation>
```

Staging verifies the complete archive and is idempotent by release digest.
Activation uses compare-and-swap against the authority generation. Workers fetch
the bounded desired snapshot over their existing control exchange, install
missing immutable packages, and atomically advance the local pointer. A failure
keeps the previous pointer and is reported by digest and reason. The authority
resolves a default once when accepting a job; retries and completion continue to
use that exact release even after another version activates.

Hard bounds are 64 handler IDs, 256 catalogued releases in total (no count per
handler: storage is the bound), 2 GiB per archive, 16 GiB total authority
archives, 4 MiB catalog metadata, 16 unreferenced staging candidates, 16
activation receipts, 1,024 bounded ledger events, 256 installed packages per
worker, and 16 GiB installed bytes per worker. A stage that would exceed a byte,
metadata, total-release or candidate bound first evicts the oldest unreferenced
releases at least `burst_min_age_seconds` old (policy value, floor one hour; unset
disables eviction), all-or-nothing and with the same complete reference evidence
as garbage collection (openspec `handler-registry-burst-headroom`). Garbage collection needs a configured retention window of at least 24
hours and one complete, set-based reference snapshot; unset retention or missing
evidence deletes nothing. The authority keeps two registry generations and the
current plus one rollback release per handler. Workers retain packages referenced
by their effective defaults, active journals, and the authority snapshot.
The private worker package root also caps installed packages at 256 and total
entries at 260, including at most three transient download/extraction/pointer
files. Startup removes incomplete transient entries from a prior crash; excess
entries refuse activation with a named capacity error.

Rollout is: ship the paired core/schema support, configure the operator policy
and worker runtime mapping, build and stage a package, activate it with the
observed generation, then verify worker status and a real A/B attempt before
migrating a consumer. Rollback activates a retained digest as a new generation;
it never rewrites accepted jobs. Existing name-only jobs and workers remain on
the legacy path until migrated.

### Authority release deployment

The live authority runs a hand-assembled overlay release directory (an older patch stack plus
the files a change touches), selected by a systemd drop-in. A change that works from `main` can
still fail in that overlay, so a release is deployed only by this procedure:

1. `tools/check-authority-release.py <release-dir>` must print `RESULT: PASS`. It runs an
   undefined-name check over `livestack_node/workloads`, proves the release's own
   `livestack_node` is the code imported, boots a THROWAWAY authority from the release on a
   scratch state dir and port, registers a real scratch worker over HTTP with a report that
   reaches every validation branch (handler inventory, activation failures, GC receipts,
   environment profiles when the release knows them), and completes one job round trip. It
   prints one PASS/FAIL line per stage with a named cause and never prints a token. Status
   answering is not enough: on 2026-10-05 an overlay whose `store.py` lacked `import re`
   booted and answered status while every worker registration returned HTTP 503.
2. `tools/deploy-authority-release.sh <release-dir> [candidate-config.json]` runs that check,
   backs up the database and config (integrity-checked), switches the drop-in, restarts, and
   verifies the LIVE authority: status answers and at least as many workers are ready as
   before. Any failure after the backup rolls back (drop-in removed or restored, config
   restored, restart). Downtime is seconds.
3. Roll back by hand with the same steps: restore the config from the printed backup directory,
   remove or restore the drop-in, `systemctl --user daemon-reload`, restart.

### Initial production rollout

The paired implementation is live in the authority and three compatible
Linux/x86_64 E2E workers. The authority was upgraded once to the release-aware
core. Its policy revision `benchday-e2e-handler-release-20261004` authorizes
only `benchday.e2e.dependencies.v1` and `benchday.e2e.full.v1`, each with
runtime `node22` and backend `rootless-docker-native`.

At generation 4 the defaults are dependency A
`8ccb0512a7dc2485762dfc7604ccb2bbba3d28eb3f124ade95d015051d3fe874` and full A
`e9bc7bdcdf07a2d68250ded54ac16cc63f322b817ff6c613e10c587d58539544`. Workers
`node-f-e2e-1`, `node-f-e2e-2`, and `node-c-wsl` report both releases, are
ready, and have no activation failures. E2E2 additionally retains full B
`09a3c85b2b0800398a8ab17664a53944ef014fc0136891e0cd8923755d980639`; activating
B and rolling back to A advanced the registry through generations 3 and 4
without an authority or worker restart. The busy-attempt integration control
also verifies that A remains pinned and the worker PID/boot remain stable while
B activates.

The aarch64 Mac Lima worker remains on legacy execution, and the retired tower
E2E workers remain offline. Build/release handlers stay explicit on the legacy
path until a separate target/runtime/caller migration. The separately staged
Hub/Web policy and admin principal are not part of this rollout. See
Benchday's `docs/harmony-worker-enrolment.md` for the worker runbook and
drop-in precedence trap.

Production workers require a separate bounded filesystem. The root-only
`workloads.provision_workspace` command exclusively creates an owned ext4 image
under `/var/lib/livestack-workloads`, installs an enabled systemd mount unit and
verifies the mounted backing file. It refuses changed sizes or unknown existing
images. A real Win One 1 GiB fixture proved idempotency, mismatch refusal and
ENOSPC at its bound, then was removed after verifying loop-device detachment.
Win One now has its persistent 128 GiB worker filesystem mounted at
`/var/lib/livestack-workloads/node-c-wsl/workspace`. WSL reports also account for
configured Windows backing filesystems and their free-space reserve.

## Enrollment deployment (2026-09-08)

Livestack main is shipped through `9b7a1ea203656ffd859180729e2456da3248e55f`.
The authority runs as the enabled user service `livestack-workload-authority`
on node-a, bound only to `100.64.215.1:8810`, with a 32 GiB object cap.
Win One runs the enabled user service `livestack-workload-worker`; user lingering
and its root mount unit are enabled. Both services load the same immutable
release directory under `~/.local/share/livestack-workload-releases/<commit>`.
Credentials are private files under `~/.config/livestack-workloads`, outside git.

The worker first reported fresh CPU/RAM/disk headroom in observe-only mode, then
enabled only `harmony.probe.v1`. Job `adff3bf47b554490855d78a9b9935d68` was submitted
from the tower and completed by `node-c-wsl` after the submitting process exited.
Its returned artifact proved the exact source manifest, attempt identity,
0.1 CPU quota and 128 MiB memory cap. The real Win One workload/scheduler suite
passed 68 checks; the subsequent configurable-quota authority CLI test passed
locally. E2E/Docker and release handlers are not advertised; product integration
and full Benchday gate/publish remain required.

## Rootless Docker execution backend

Installed handlers may select `backend: rootless-docker`. The supervisor starts
RootlessKit in a delegated systemd unit, with its control processes in a
`supervisor` subgroup and Docker's explicit `--cgroup-parent` pointing to the
unit itself. This explicit parent is essential: a real Win One probe with only
rootless mode and `native.cgroupdriver=cgroupfs` put containers in a sibling
cgroup, outside the job's limit. With delegation and the explicit parent, a real
container inherited the 2 GiB/one-CPU parent cap and disappeared after unit stop.

The daemon and registered handler share a private user/mount/network namespace.
Images and writable layers live in the job's `docker-data` on the bounded worker
filesystem, bind-mounted at a short namespace-local path to avoid Unix-socket
path limits. Client configuration is private too; inherited Docker contexts or
Buildx endpoints cannot select a developer's builder. Fixed handler commands
remain responsible for requesting any exclusive host ports they publish; the
rootless port driver does not make published host ports collision-free.

Docker logs flow through the existing bounded execution writer. Container logs
rotate at 4 MiB x 2 per container and all Docker storage remains under the hard
workspace byte cap. Short RootlessKit control state lives under
`/run/user/<uid>/hw-<unit-hash>`: one active directory per worker attempt, removed
only after its cgroup is empty and an owner marker matches. Interrupted attempts
retain their cleanup claim. Subordinate-UID image files are deleted through a
bounded-time rootless cleanup command before completion/cleanup acknowledgement.
The production controller's service cap also covers that cleanup subprocess.
Exit code 75 is reserved for Docker preparation infrastructure failures.

Win One now has `uidmap`, `rootlesskit`, `slirp4netns` and `docker-buildx`
installed. Package installation did not replace or restart its host Docker daemon;
`unchain-render-worker` retained start time `2026-09-08T01:33:09.570642946Z`.
Live enrollment still advertises only the probe; the new backend is not yet
connected to Benchday E2E, release handlers, persistent image caches or the train.

Validation on Win One: the complete workload/scheduler suite passed 75 checks
in 66.57 s, including real Docker container and BuildKit process membership,
CPU/RAM inheritance, lease-triggered teardown, subordinate-UID layer cleanup,
HTTP worker source/artifact delivery and product-failure classification. The
worker's minimal environment now receives a private `XDG_RUNTIME_DIR` and the
system-administration executable paths Docker needs. Infrastructure failures
retain bounded log artifacts; uploads refused by a cancellation fence proceed
to reconciliation instead of escaping the worker as an uncaught HTTP error.
The host Docker socket's copy-up alias is also removed from the private namespace.

## Live dependency workload (2026-09-08)

The authority and Win One worker now load immutable release
`7b15ee715b8ad1fd6e04bcd1e60fd7658db9b815`, superseding the probe-only
rollout described above. The generic CLI captures, uploads, submits, reads
status and downloads artifacts using the existing authenticated APIs. It
requires no build tools on the submitting machine.

Benchday owns the installed `benchday.e2e.dependencies.v1` handler. Job
`8f61381385a24e94922777cd399e6cfc` transferred a 488,755,200-byte exact-source
archive and completed four cold locked npm installs on Win One in 58.80 s.
The submitting process had exited; the worker completed and returned the
preparation artifact through the authority. Source SHA-256:
`2961eba795221c4705662d2ad42777392a5716100f870ce8a20552a54f6c8f37`.
Preparation artifact SHA-256:
`d380c11f4c1fec88070c6478ed9ab72d7c4badbda3a06295d8d5f4928ca0d976`.
This proves a real cross-machine dependency job, not a full E2E or release.

Benchday handler release `5fe6524dec8f2aeab10d62e02507c740dd69ecd8` is now
installed with complete captured-file verification around dependency installs.
Job `dd4bbd696ce4406eaf1b1172d7dc35ef` validates that stronger handler against
the same input and succeeded with every captured file preserved. Its preparation
artifact SHA-256 is
`ce42b8b0349e631c495435f905430f501b857187cf1356da4bfc83ffcdbcd7c6`. The existing render
container remained running with start time `2026-09-08T01:33:09.570642946Z`.
Persistent caches, train/release routing, shared co-resident accounting and
the full Benchday test/publish gates remain required.

## Process-budget evidence from the first full Benchday job

Job `c25019d6a8b24599bd537c0d51be7457` built its cold private image and
started real E2E assertions. It ended when runc could not spawn another process;
the harness reported assertion-phase failure plus unclean teardown. The fixed
512-task default was a likely constraint, but the old cgroup was already gone
before its pids counter was read. Recorded memory counters showed zero OOM
kills, about 2 GiB anonymous memory and 6 GiB file cache at the 8 GiB cap.
The worker stopped its cgroup and cleaned the workspace; the host render
container retained its original start time.

Installed handlers now specify `max_tasks` (default 512, integer 1–8192).
The bounded wrapper records fixed-size cgroup CPU usage, peak memory, peak
process count where supported, OOM kills and pids-limit events before exiting.
A nonzero exit with a resource-limit event is infrastructure, not product
failure. These counters use the existing bounded execution receipt/job store.
`infrastructure_outputs` explicitly retains handler diagnostics for such failures.
A real 12-task test proves refusal, kernel evidence, cleanup, retained artifact
and the existing bounded infrastructure retry path. Benchday separately treats
unclean harness teardown as infrastructure, irrespective of the assertion phase.

Deployment update: worker runtime `c6062ddaca34cb5225ff679fa750c10cc670d26d`
is enabled on Win One after 22 real supervisor/worker/Docker checks passed in
66.44 s. The authority still runs `7b15ee715b8ad1fd6e04bcd1e60fd7658db9b815`;
its protocol and store did not change. Full handler release
`23f0f8fccfe881737f2384e7008683a898d9fc37` uses `max_tasks: 2048` and retains
`preparation.json` and `e2e-result.json` even on infrastructure failure.
Second full job `b1e02a45dd394cfb99de15fe31691145`, attempt
`49738f3cea184bc08dc65e39f8ba1008`, is running against the same accepted source
bundle. This is a validation attempt, not a reported passing gate. Do not
restart or replace it merely because an observation request times out.

## Worker source cache

`input_cache_bytes` enables an owner-scoped, SHA-256-verified archive cache on
the worker's dedicated workspace filesystem. It is disabled unless configured.
`input_cache_entries` is bounded to 1–32; metadata is bounded to 64 KiB and
atomically fsynced. Misses reserve the maximum accepted transfer before writing
staging bytes, so downloads cannot temporarily exceed the cache byte budget.
Every hit verifies the complete archive digest before extraction.

Idle worker steps prune expired entries after restart reconciliation; admission
may evict least-recently-used unretained entries at capacity. `retain` is sticky
per owner/digest but protects an entry only while it was used within
`input_cache_retained_seconds` (default 7 days; null = permanent); a lapsed
retained entry evicts like any other, so abandoned retained jobs cannot fill the
cache. `input_cache_entries` is hard-capped at 32 by the constructor and index
format: a larger value fails worker startup, it does not raise the bound. A null retention window disables eviction/expiry and a full
cache refuses rather than deleting content. No pruning runs while an attempt
uses its input. Crash leftovers are owned, uncommitted staging files and are
reconciled separately. The dedicated filesystem remains the hard overall bound;
cache use is automatically reflected in measured disk headroom.

Real HTTP/systemd checks prove a second accepted job runs after the authority's
source file is removed, including across supervisor restart; ordinary cache
entries evict at pressure, retained entries do not, and a disabled deletion
window refuses capacity. Corrupt cached bytes are refused before execution.
The cache is not yet enabled on the production worker because its current full
E2E validation attempt is still running. Image/build caches remain separate work.

## Completion observation race

Win One's full attempt `49738f3cea184bc08dc65e39f8ba1008` returned a complete
324-assertion manifest with clean teardown and three non-quarantined failures,
but its worker completion was infrastructure/WorkloadError and triggered a retry.
The retry was cancelled through the authority and cleanup acknowledged.

A real HTTP/SQLite/systemd regression test reproduces a receipt being published
between the worker's first read and its observation of a stopped unit: before
the fix, a real exit code 7 becomes a queued infrastructure retry. The worker
now re-reads the receipt before declaring a stopped execution result missing.
All 17 worker checks pass on Win One (24.19 s). This establishes the race and
its correction; the old runtime omitted exception detail, so the original
full attempt's exact exception cause cannot be conclusively attributed.

Runtime `87ab8774f63f9d7a86f3eae6e8966357044274bc` is deployed on Win One,
with the source cache enabled at 8 GiB / 32 entries / 14-day retention. The
authority and installed product handlers are unchanged. Deployment occurred
after the cancelled full retry's cleanup and an empty worker journal.

Two actual enrollment jobs used the same 488,755,200-byte accepted archive:
`0f51f492e3664d88ab071da2b5890b11` completed in 52.862 s cold;
`116a618447324c50a837e235a2f1e9f0` completed in 17.634 s warm. The cold job
succeeded on its first attempt; the warm job required two attempts across
worker reconciliation (not a systemd service restart). Its final receipt
matches attempt `2cd4e2ac88ea4e5c88c9993233392a1f`. The worker log names a
CalledProcessError but omits its command/error detail; this remains to diagnose.
Both final receipts have zero OOM/task-limit events. The cached archive's
inode, size and mtime were unchanged, with its usage timestamp refreshed.
Receipt digests are `c27209b0c9278e47fd060bae209a4f51fdec89ea5ee60d5fb74f0d41d23db85b`
and `3971a9d74713ea0fc3ea0998a40435356ff3b21e5c5df522baa2a34e02b27dc8`.
This measures source delivery/extraction and a tiny probe, not E2E or build
cache performance. The existing render container kept its original start time.

The cleanup path has a second reproduced race: a real transient systemd unit
removed between inspection and stop makes `systemctl stop` exit 5. Previously
this raised CalledProcessError and left reconciliation to retry completed work.
Cleanup now accepts that code only while still verifying terminal/missing
unit state and the captured cgroup's emptiness; other command failures remain
errors. All 26 real supervision/worker checks pass on Win One in 27.19 s.
This reproduces a failure matching the warm probe's exception class, although
the old log did not retain enough detail to prove its exact command.

Cleanup fix runtime `9ccf62b3b4daae27faebf48d541958dbc69aa5e5` is deployed
on Win One. Cached probe `b9f710dcb8d14bf2bc20d3954435bffb` completed in
7.632 s on exactly one attempt (`26081cac35034fc49fddb4ef015bd2de`). The
downloaded SHA-256-verified receipt matches that attempt, 0.1 CPU / 128 MiB
limits, and the accepted source manifest. Receipt digest:
`e39374efc3e8f5c4b59960489652f1db2e4e39b0e95cb29db48132f8503b9218`.
No OOM/task-limit events were reported; the journal was clear, no job units
remained, and the render container retained its original start time. This is
single-attempt runtime/cache proof, not a passing full E2E gate.

### Named source references (authority deployed; product rollout pending)

`GET/POST /v1/workloads/references/<name>` exposes caller/admin-owned retention
roots for immutable inputs that are not yet referenced by a job. POST accepts
exactly `digests` (at most 16 SHA-256 values) and `expected_revision`. Every
object must already be ready and readable by that principal. Ownership and
replacement run in the same SQLite transaction as the revision check; stale
writes receive 409 and identical retries are inert. Worker principals cannot
change references. Reads reveal only that principal's named root.

The new `blob_references` table holds at most 1024 names globally. Each key is
bounded by the existing 160-character name validator, each digest array by
16 entries and a 2048-byte SQL check, and revisions by the safe-integer limit.
Admission refuses at the name bound. Clearing a root writes an empty array and
advances its revision, preserving the fence against old requests after reuse.
Callers should reuse stable workflow names, not create a name per artifact.
The existing object byte/count bounds still apply; retained content cannot be
evicted to clear a capacity refusal. Blob pruning excludes the union of named
roots and existing job/attempt references. Releasing one root never revokes
another root or a job reference.

Real SQLite/CAS/HTTP tests cover restart, pruning, independent release, owner
and worker isolation, stale/duplicate updates, concurrent writers, atomic
refusal, and the structural bounds. The authority deployment is verified below; the Benchday publisher integration
still awaits product rollout. That publisher must coordinate
its hub publication and pending/current references before it can safely release
superseded source inputs.

Named-reference authority runtime `77875bcffe4a8bb84c0fa660fed123027a66516c`
was deployed on node-a at 2026-09-08 20:20:44 EDT. The authority
restarted as PID 46130 with zero service restarts; Win One re-registered ready
with a heartbeat age of 2.7 seconds. All eight existing jobs remained terminal
and there were no unfinished attempts. The consistent pre-upgrade SQLite
backup is 81,920 bytes, private, at the authority state's fixed
`before-reference-api.sqlite` path. Installation refused while any job/attempt
was live and capped retained runtime directories at three, the archive at
64 MiB, and this backup at 128 MiB.

The first broad archive extraction refused a tracked virtualenv's absolute
symlink before touching the service. Deployment instead extracted only the
committed `node-py/livestack_node` package with the tar data filter and a
completion marker. The never-activated partial extraction was removed.
The live reference API returned an empty integration root, and a legitimate
retain/read/release cycle for source
`a989f7d311c98ce0bc3acf7891b82094bdab67ba805e23715dfd43489167d27f`
completed on the separate stable `benchday.authority-rollout` root. It is now
empty at revision 2. No E2E job was launched for this rollout; the Benchday hub
integration and source publisher are not yet deployed.

### Resumable immutable transfer — implementation in progress

The first automatically dispatched Benchday full job failed after three input
transfer attempts. Its authority object still hashes correctly; authority logs
show socket write timeouts under the 15-second connection limit. At the observed
cross-continent rate, restarting a roughly 490 MB transfer loses minutes of
progress. Add authenticated single-byte-range reads over the existing pinned
blob handle, then bounded client retries with final whole-object digest checks.
Authorization is rechecked for every range, including current attempt fences.
Do not append a JSON response after binary headers have been sent. Range
support alone is not a recovered worker download; deploy and prove the complete
client/server path before claiming remote execution reliability.

Client resume implementation: `InputTransfer.get` retains only bytes actually
written to its private temporary file during the same call, resuming with
explicit ranges after a connection failure. Range offsets, lengths, total
size and optional ETag are validated before accepting data; the complete
SHA-256 still gates destination rename. Initial ordinary GET preserves empty
object and legacy-authority compatibility; an old authority ignoring a
nonzero resume is refused. Bounds: 4 MiB resumed ranges, 64 KiB read buffers,
eight total transient failures (progress does not reset this), one hour total,
and ceil(max_bytes/4 MiB)+9 HTTP requests. Each failure backs off at most two
seconds. Authorization/identity errors are terminal, and the existing finally
cleanup removes partial files on failure. Deployment remains pending.

### Resume runtime deployment — 2026-09-08 21:17 EDT

Runtime `2e8546f228c1a06474d5a20e786054337a151ecd` is merged/pushed to
Livestack main and installed on the tower authority and Win One WSL worker.
The authority was stopped before checking its durable attempt table; zero
unfinished attempts allowed the worker upgrade. Referenced runtime releases
were preserved and unreferenced old installs pruned to three per host, with
64 MiB archive/cleanup bounds. An initial Win One extraction was attempted
before SCP completed and refused the partial archive; only that unactivated
partial runtime was removed, then extraction succeeded after transfer ended.

Authority PID 727824 has zero service restarts; Win One worker PID 265005
re-registered ready with heartbeat age 1.0 s. The live authority returned
206 with `Content-Range: bytes 0-31/229048320` and exactly 32 bytes for a
retained integration input. A full train was submitted through normal
`benchday test queue`: cargo `tt_fad1b703-493a-4789-9f25-46bcd562a55f`.
At this checkpoint it was boarding, so no successful transfer or full-suite
verdict is claimed. The failed earlier job remains terminal and was not
restarted or rewritten as a success.

### Progressing slow readers — follow-up fix, not deployed

The resumed live full job exhausted its first attempt's transfer retry budget.
An authenticated 64 KiB range from Win One completed in 1.42 s, while the
ongoing attempt accumulated only about 6.5 MB over minutes. The authority was
still aborting streams. A real HTTP test with a bounded send buffer, .3 s
socket deadline and a reader consuming 4 KiB every .01 s reproduced truncation
with the 1 MiB sendall writes. 64 KiB writes also failed that test; 16 KiB writes
completed the whole 2 MiB response. The same deadline remains in place. Seven
real slow-reader/range/resume/transfer checks pass after the change. Authority
rollout and a completed cross-continent transfer are still required.

### Optional compressed source transport (2026-09-08)

`archive.capture(..., compression='gzip')` now produces deterministic gzip/tar
bundles (empty gzip filename, zero timestamp, fixed compression level). Raw tar
remains the default until eligible workers are upgraded. `unpack` accepts both,
verifies the encoded blob digest first, and preserves expanded-byte/file/mode
and path bounds. Eight real archive tests pass, including compressed replay,
legacy extraction, expanded-size refusal and transport-header tampering.
Measured against the live 229,048,320-byte Benchday input, gzip level 3 produced
105,261,452 bytes in 4.75 seconds locally. This is a compression measurement,
not a completed China transfer or throughput guarantee. The active raw input
job remains untouched; deploy decoder support before enabling compression in
publishers. No worker is advertising compressed-input support yet.

### Encoded blocks preserve queued input identity (2026-09-08)

The private `X-Harmony-Block-Encoding: gzip` negotiation compresses up to 4 MiB
of an existing immutable object per response. Content-Range names original
object offsets; Content-Length names wire bytes under this explicit codec.
This is not HTTP Content-Encoding and generic clients never receive it without
requesting the extension. First requests select a bounded block; subsequent
requests use the existing original-byte Range contract. Incompressible blocks
and legacy peers use raw bytes. The object ETag and final SHA-256 are unchanged.
The client buffers at most one bounded encoded block, limits decoded output,
checks gzip integrity, and retries an interrupted block from its original
byte offset. No disk cache or object mutation is added. Server connections
remain capped at 32; each encoder handles at most 4 MiB of source at once.
Real authority/fault-proxy tests pass multi-block resume, corrupt-block refusal,
empty/small objects, and the existing raw-only/slow-reader regression cases.
This allows queued raw archives to benefit without rewriting accepted job specs.
Deployment is pending while the production worker remains observe-only.

## Three applications, one authority (2026-09-20)

Planned in `_plans/one-job-fabric.md` (umbrella `hub-and-compute-convergence`):
attune submits `attune.produce_item`, benchday submits `benchday.thumbnail`,
unchain submits `unchain.render_chunk` — one workload authority, three caller
principals, no second job broker. Four additions carry it:

- **The owner label.** Submission accepts a `labels` map (at most 16 entries);
  the reserved `labels.owner` carries the end user's fleet owner string
  (`<app>:acct_<id>`). It is authorized at the HTTP boundary exactly as
  `/fleet/admit`: it must start with the caller's `delegate_prefix`, otherwise
  403, and a principal without `delegate_prefix` may not set it at all. Labels
  persist on the job row (`jobs.labels`) and are returned by list/get, so a hub
  can ask "what is running for acct_a". A hub authenticates many people with
  one credential; account provisioning stays the hub's job, not the
  authority's.
- **The lease on the worker.** The attempt environment carries
  `HARMONY_OWNER` (the label owner, else the principal id),
  `HARMONY_FLEET_URL` and `HARMONY_FLEET_TOKEN` (a delegating fleet principal
  for the worker, from its configuration). A model-bound handler admits
  through `POST $HARMONY_FLEET_URL/fleet/admit` with
  `Authorization: Bearer $HARMONY_FLEET_TOKEN` and `owner: $HARMONY_OWNER`, so
  the fleet ledger's Grant names the end user, not the worker; it heartbeats
  and releases the lease. `livestack_node.workloads.lease_helper` does this
  for Python handlers and records admitted lease ids in
  `$HARMONY_OUTPUT/leases.json`. Attempt cleanup releases every lease still
  recorded there — including after a crashed or killed handler — so fleet
  capacity cannot outlive the attempt. The authority still places by CPU,
  memory and disk only; GPU residency remains Harmony's question at run time,
  never the authority's at placement time.
- **The per-principal cap.** `Principal` gains `max_running` and
  `on_cap: "queue"|"refuse"` (default `queue`). Placement counts running
  attempts per job owner before the queued loop and skips a capped owner's
  jobs with `reason="principal at max_running (N)"` without blocking later
  owners, so one application's backlog cannot starve another's. `refuse`
  answers submission 429 naming the count. `GET /v1/workloads/jobs` reports
  the caller's `principal: {max_running, running}`.
- **The principal table.** `authority.json` names the callers beside
  benchday's existing principal: `attune-hub` (`delegate_prefix: "attune:"`,
  `attune.produce_item`, `attune.source_connector`, `max_running: 2`),
  `benchday-hub` (`"benchday:"`, the thumbnail/title/ASR/E2E/release
  handlers, `max_running: 4`), `unchain` (the render/TTS/ASR handlers, no
  prefix — its jobs are owned by the principal itself) and `sorbonne`
  (a capped `max_running: 1` teaching tenant). Handlers reach workers as
  immutable per-application bundles named in the worker configuration; the
  multi-bundle note lives in benchday's
  `~/benchday/docs/harmony-worker-enrolment.md`.

The wire and the durable state machine stay backward compatible: a caller
that ignores every new field behaves exactly as before, legacy specs keep
their idempotency bytes, and old databases gain `jobs.labels` /
`attempts.progress` columns additively at open. A progress channel rides the
existing worker heartbeat: a handler writes `$HARMONY_OUTPUT/progress.json`
(`{phase, detail?, fraction?}`, the jingway JobProgressSchema shape), the
worker forwards it, the store keeps only the latest, and `GET jobs/<id>`
returns it — absent, not null, when never reported.

Verified 2026-09-20: `tests/test_workload_labels.py` (owner inside/outside
prefix, prefixless refusal, persistence), `tests/test_worker_lease_env.py`
against a fake fleet broker (Grant names the label owner; a killed handler
leaves no live lease), `tests/test_placement_principal_cap.py` (40 queued
attune jobs at cap 2 never block a benchday thumbnail; 429 on refuse;
job-list `principal` block) and `tests/test_workload_progress.py` (a handler
reporting `tts` then `stills` is read back in order; missing-heartbeat and
absent cases).

## Measured host memory and learned claims (2026-10-02)

Change: `openspec/changes/host-memory-ledger/` (design, rollout, verification). This
section supersedes two statements above: a worker's `capacity` is no longer the
description of a host (it is an optional operator ceiling; absent, the worker offers
the measured machine), and on a host whose workers report `host` the memory charge is
a learned claim, not the `admit` vector. CPU and disk are unchanged.

Deployed 2026-10-02 ~02:35–02:50 UTC:

- Authority (node-a): release
  `a8710d11…+placement5dd5992+hostledger49882a86`, drop-in
  `livestack-workload-authority.service.d/40-host-ledger.conf`. Overlay of
  `hostview.py`, `workloads/{placement,model}.py` and the `register` hunk of
  `workloads/store.py` (the running release's `store.py` predates main's
  terminal-result changes, so main's file was not copied). The 3 store tests that fail
  on it (`*_terminal_reason`, `cleanup_flip_*`) fail identically on the previous release.
- node-f workers `node-f-e2e-1`/`-2`: release `native-route-bbf4d538+hostledger59d121d3`
  (workers do not run placement, so f5e4dfa4's change does not apply to them),
  drop-ins `40-host-ledger.conf`; configs (backups `*.bak-hostledger-20261002T*`) lost
  `capacity` and the 4 GiB `memory_reserve_bytes` and gained `host_services` (klein-0/1,
  harmony-image, polyasr, polytts, harmony-embed-cpu). Rolled through the authority's
  drain (`claim_enabled: false`, restored afterwards), each worker restarted idle.
- Every other worker is still on its old release and is placed exactly as before.

What the first live decisions said (02:45 UTC, no e2e attempt running on node-f):

    insufficient host memory: claim 10.0 GiB > free 3.7 GiB (available 18.8,
    reserve 1.0, running attempts 0.0, model servers 14.0, admitted now 0.0)

- The e2e claim is 10 GiB: the last 20 succeeded `benchday.e2e.full.v1` attempts peak
  at 5.6–10.0 GiB (the 10.0s are the cgroup cap). The last 20 attempts of ANY outcome
  peaked at 2.5–7.8 GiB because most died in preparation, which is why only successes
  teach (f5e4dfa4).
- The 14 GiB is `harmony-klein-0`'s load transient (`memory.peak` 16.0 GB, current
  0.9 GB). klein is `ResidencyPolicy.UNPINNED` with `idle_seconds` 900, so it is evicted
  between bursts and every burst after an idle period reloads it through host RAM
  (FLUX.2-klein transformer + text encoder before NF4 quantisation). The transient
  recurs; charging it is correct.
- Only 18.8 of 31 GiB was available with nothing of ours running. `/proc/meminfo` showed
  Zswap 6.3 GB holding 14.7 GB of compressed swap, and `/tmp` on node-f is a 16 GB
  **tmpfs** holding 13 GB of agents' build/test trees (`/tmp/benchday-val` 4.4 G,
  `benchday-stream-daemon` 3.7 G, `benchday-streams-core` 2.3 G, `benchday-e2e-tsx-hub`
  1.5 G). tmpfs is RAM or swap; it belongs to no service, so no ledger can charge it,
  and it is most of the 13 GiB of swap charged to `user-1000.slice` with no live child.

So node-f cannot hold one e2e attempt (10 GiB) beside klein's reload (14 GiB) on what
is left after `/tmp`; the authority now says so instead of admitting two and swapping.
Remedies are outside the ledger: put build trees on disk (or `/tmp` on disk on a build
host), make klein's load stream to the GPU instead of materialising ~16 GB in host RAM,
or move klein. Not done here: the GPU planner does not yet consult the host view before
a model load (design §6), and no worker other than node-f's sends `host`.

### Corrections deployed 2026-10-02 ~02:58–03:00 UTC (livestack a7e284ce)

- Authority: `…+placement5dd5992+hostledger224dce34` (overlay of `hostview.py`,
  `workloads/{placement,model}.py` on the f5e4dfa4 release; same 3 pre-existing store
  test failures as before).
- node-f workers: `native-route-bbf4d538+hostledger224dce34`; restarted idle by a
  transient `hostledger-roll-<worker>` unit that waited for `active.json` to vanish.
  `host_services` restored as `{path, residence}` for klein-0/1 (8213/8214),
  harmony-image (8210), polyasr (8766), polytts (8100), embed-cpu (8220), replacing the
  coordinator's `[]` stopgap (`*.bak-stopgap-*`; this deploy's backups
  `*.bak-hostledger2-*`). The cache-inflated `host-peaks.json` (klein-0 17.8 GB,
  polytts 12.6, polyasr 6.3) was renamed `*.cache-inflated-<ts>`; the new code learns
  into `host-peaks-nonreclaimable.json`.
- klein-0/1: `/etc/systemd/system/harmony-klein-{0,1}.service.d/50-idle-sweep.conf`
  points at `~/.local/share/livestack-releases/imagegen-20260930+idlesweep224dce34`
  (the imagegen release plus ONLY the serve.py idle-sweep hunk; restarted while
  `/livestack/residence` showed `busy: false`). harmony-image (same release) and the
  embed node (`embed-9a1b65eb`, which has its own working loop) were not changed.

First readings after the roll (03:00 UTC): services' non-reclaimable figures 0.06–0.64
GiB with no unit resident, so the model-server term is ~0 (it was 14.0 GiB from
klein's page cache). One e2e attempt ran on node-f-e2e-1; a second would see
`free = 18.8 - 1 - (10 - 0.7) - 0 ≈ 8.5 GiB < claim 10 GiB` (the claim is still the
cache-inclusive `memory_peak_bytes` until succeeded attempts carry
`memory_nonreclaimable_peak_bytes`).

### 2026-10-02: a breach of the job's OWN limit ends the job, it does not retry

A resource-limit event stays an infrastructure outcome (the product code is not
wrong), but the authority no longer re-queues it: the limit that killed it is the
job's own `need` (or the handler's `max_tasks`), so a retry runs the same spec
into the same cap and near the line passes only by luck. Seen with Benchday's
first admitted macOS release build (job `cb5fc699`, attempt `9b6c583a`): footprint
peak 6,472,464,832 B against a 6 GiB need, killed, re-queued, and heading for the
same kill. The job now fails with `reason` = `resource limit: …` naming the peak
and the declared need; the caller raises its need. An infrastructure end without
a limit breach still retries.

### 2026-10-08: measured usage survives a kill, and declarations are audited

Replaces the statements above that a resource-limit event is read only from the exit
receipt and is an *infrastructure* outcome. The wrapper still dies with the unit when the
kernel OOM-kills it (`OOMPolicy=kill`), so no receipt exists; the unit cgroup is gone by
the time `ActiveState` is `failed` (measured, `node-py/docs/measured-resources.md`), and
the worker now classifies from the failed unit's retained `Result`/`OOMKills`/`MemoryPeak`/
`CPUUsageNSec` plus the last loop sample. The job fails with the typed cause
`resource_limit` (kind `memory`/`tasks`/`disk`, observed, declared, `retryable: false`) on
the job result; the raw attempt outcome remains `infrastructure`. The authority keeps a
bounded per-handler history (`resource_history`), flags `declared_below_observed` /
`admit_below_typical` in `GET /status` and the roster, can optionally refuse (`resource_floor`,
off unless configured) and validates reported metrics against definitions
(`metrics_schema.py`). `placement._learned_peak` now reads the same history. Design:
`openspec/changes/measured-resource-declarations`.

### 2026-10-08: work scopes, typed causes and structured blockers

Supersedes the statements above that cancel is per job and an owner is only the principal, and that an
infrastructure end is one undifferentiated value. Design and rationale: `openspec/changes/work-scopes-and-cascade-cancel`
and `openspec/changes/typed-outcome-causes-and-blockers`.

- **Scopes.** A schema-4 submission may name `scope: {key, lease_seconds?}`; the key is opaque (ZZOPS uses
  `zzops:<app>:<kind>:<id>`). `POST /v1/workloads/scopes/<key>/close {reason}` cancels every non-terminal job in it with
  the same code as owner cancel, refuses later work (`409 scope_closed`, including a replay of an existing key) and is
  idempotent; `.../renew {lease_seconds?}` extends the lease (`409 scope_closed` once it is gone, `404 scope_not_found`
  if never opened); `GET .../scopes/<key>` reports state, lease, close reason and per-state counts. Every scope has a lease:
  default 30 minutes, bounded 5..240 minutes (owner decision 2026-10-08), and `_expire` closes a lapsed one
  (`closed_by: authority`, reason `lease expired`, at most 16 per call). Closing an unknown scope creates it closed. A scope holds
  at most `scope_jobs` (256) jobs and an owner at most `scopes_per_owner` (256) open scopes (`429 scope_capacity`).
  `limits.scope_required_handlers` makes a handler refuse unscoped work. A refusal raised after an expiry cascade commits
  the cascade first (`RefusedAfterCommit`). Failure mode to remember: an owner that cannot reach the authority for longer than its
  lease has its jobs cancelled, healthy or not.
- **Causes.** Every terminal job carries `cause: {kind, retry, evidence}` (closed list in `workloads/causes.py`; `retry` is advice:
  `same | elsewhere | after_change | no`). The authority derives it from the completion, so no worker release is needed for the
  kinds it can already see; a row that ended before this change reports `cause: null, cause_reason: "predates_causes"`.
  `unknown` names what could not be read and is never guessed to be an OOM kill. The ledger's `resource_limit` result cause stays;
  `cause.kind` is `oom_killed` / `pids_exhausted` / `disk_exhausted` for the same events. The worker now also reports systemd's
  `Result` and `ExecMainStatus` (`resources.unit_result`, `exec_main_status`) so `Result=timeout` reads `wall_time_exceeded`; that
  reaches the authority only after a worker release.
- **Blockers.** A queued job's `placement` is `{since, evaluated, blockers[{worker, host, code, detail}], truncated}` with `code`
  from `placement.BLOCKER_CODES`; written only when the set of (worker, host, code) changes or once a minute, so `since` is the age of
  the current wait. `reason` keeps today's text, now written only when it changes.
- **Opt-in deadlines** (schema 4, submitter chooses; Livestack imposes none): `max_queue_seconds` expires a never-attempted job as
  `unplaceable` with its last blockers; `progress_deadline_seconds` fails a running attempt whose reported progress document has not
  changed that long (`stalled_no_progress`). Deviation from the proposal: both are submission fields, not a handler declaration, because
  the authority is the one that must know them.

## GitHub Actions as a Harmony workload provider (2026-10-03)

Harmony may place explicitly configured handlers on a single-assignment,
GitHub-hosted runner. The authority owns the durable job, dispatch outbox,
correlation id, capacity slot, cancellation and run reconciliation. The
authority dispatches and inspects the configured workflow with this host's
existing private GitHub CLI credential. The runner exchanges its GitHub Actions
OIDC token for a short-lived, fenced Harmony worker credential only after the
authority validates the signing key, repository id, immutable workflow ref and
SHA, event, actor, live run, attempt, job and correlation through GitHub's API.
GitHub emits the OIDC `run_attempt` as a canonical decimal string; the verifier
normalizes that field before comparing it with GitHub's integer API value.
The runner receives one job and exits. It cannot register as a general worker
or claim another handler.

The normal Harmony transfer protocol remains the only path for source and
attempt-scoped artifacts, with its existing size, digest and fence checks.
Compilation authorization is revalidated against the same live grant before
each admitted compiler launch. Provider capacity remains occupied until both
the Harmony job and its GitHub run reach terminal cleanup. A lost dispatch
response is reconciled by correlation instead of being blindly dispatched a
second time.

Provider setup with the existing `gh` credential, the HTTPS edge relay, OIDC
claims, the private Headscale boundary, workflow pinning, resource bounds and
rollout steps are in [`_plans/github-remote-workloads.md`](_plans/github-remote-workloads.md).
The handler is enabled only when those controls and the tagged hosted `--no-upload`
proof are in place.

## Retained task environments (implementation in progress)

This adds disk-only continuity to the existing workload API. Every edit, build,
development check and explicitly scoped task-E2E execution is still a new
queued workload with ordinary CPU/RAM admission, a supervised attempt and
cleanup. When cleanup is acknowledged, the compute claim ends while the
authority may keep a bounded logical environment and compatible compiler or
dependency state. Editing between jobs holds no worker slot.

The request contract is schema 3 on the existing `POST /v1/workloads/jobs`
route. It adds `environment: {key, reuse: "prefer"}` or
`environment: {handle, reuse: "prefer"}`. A stable key is principal and
delegated-owner scoped; the authority returns an opaque handle during job
admission. It is not a path, worker name or credential. The job's idempotency
key remains the identity of one source/options/reference request; changed
source gets a new job in the same environment. `GET /v1/workloads/capabilities`
is the authenticated preflight, and `GET /v1/workloads/environments/<handle>`
inspects retained state without creating a job.

Capability response example:

```json
{"versions":[1,2,3],"environments":{"version":1,
 "handlers":["benchday.compilation.flutter-check.v1"],
 "forbidden_handlers":["benchday.full-test-train.v1","benchday.publish.v1"]}}
```

The caller checks capabilities before source upload. An explicit environment
request fails with a named unsupported/scope refusal if the installed authority
or handler cannot honor it; the SDK never strips the field. Legacy schema 1/2
requests keep their old request identity. CLI examples:

```sh
python -m livestack_node.workloads.cli --config <private-config> submit request.json \
  --environment-key <stable-task-key>
python -m livestack_node.workloads.cli --config <private-config> submit request.json \
  --environment-handle <opaque-handle>
python -m livestack_node.workloads.cli --config <private-config> submit request.json --no-environment
python -m livestack_node.workloads.cli --config <private-config> environment get <opaque-handle>
python -m livestack_node.workloads.cli --config <private-config> get <job-id>
```

Authority enrollment is explicit and handler-owned. Development handlers may
be listed with purpose `development`; task-specific E2E handlers use purpose
`task_e2e` and carry at most 64 unique exact check IDs. An optional finite
authority allowlist can further restrict those IDs. The installed handler
validates the IDs against each immutable captured source and refuses a
selection that expands to the full suite before preparation or execution.
Full/coalesced E2E and publishing/release handlers are enrolled only as
forbidden purposes and reject environment references. They keep their existing
unified coordinators. The caller cannot declare or widen purpose, convert a
full run into a task run, or attach an environment to publishing.

Linux workers need two separate storage areas: the existing per-worker attempt
filesystem and one project-quota environment filesystem shared by all worker
identities on the same physical host. Provision the shared volume once for that
host; do not give each worker a private environment volume, or a returning job
could not find the replica:

```sh
sudo python3 -m livestack_node.workloads.provision_workspace \
  --worker <worker-unit> --size-gib 128 --environment-size-gib 128 \
  --environment-host-id <physical-host-id>
```

The worker config's `task_environments` object points to that mount and names
`host_id`, the fixed installed quota helper, its private project-ID range, and
at most 32 installed profiles. Each profile fixes allowed handlers, purpose,
toolchain-probe argv, cache contract and at most 16 declared cache components.
Install the helper as a root-owned executable at
`/usr/local/libexec/livestack-task-environment-quota`; its root-owned config is
`/etc/livestack/workload-environment-quota.json`. The only delegated operations
are `probe`, bounded `usage` reads and per-handle `ensure`; the worker cannot
select a mount or raise its hard ceiling. Run the root positive-control script
`node-py/scripts/task-environment-quota-control.py` on every candidate host
before advertising an environment profile. The control must observe a child
write fail with `EDQUOT` while another project's quota remains intact.

For ext4, set the mount root to `root:<worker-primary-group>` with mode `01770`.
The sticky bit protects ext4's root-owned `lost+found` from worker jobs while
letting the worker manage its own environment directories. The worker accepts
only that exact root-owned, mode-`0700`, same-filesystem recovery directory.

The enforced default ceilings are 32 GiB per replica, 128 GiB per owner per
host, 256 GiB total per host (also capped by the provisioned volume minus its
reserve), 64 environments per worker host, seven idle days and 30 absolute
days. Authority metadata is capped at 1,024 global and 64 per owner; replicas
are capped at two per environment and 64 per host. Missing/zero destructive
retention disables admission and does not delete. A missing quota backend
disables that worker's environment capability. Cleanup, source reconciliation,
profile mismatch and eviction are explicit receipts/reasons; deletion failures
remain charged until a later successful sweep.

The environment filesystem retains source mirror, declared dependency/build
caches and bounded metadata only. Credentials, sockets, databases, test
fixtures, process state and output artifacts remain attempt-owned. Before a
handler starts, the worker reconciles the full immutable capture (including
removed files) and exposes only that handle's source tree through the supervised
attempt view. It verifies source integrity again before parking state. The
authority fences each writer generation; the local host lock serializes
different worker identities that share the filesystem. An uncertain cleanup or
stale generation invalidates local reuse and causes reconstruction.

Placement first applies normal handler, host, resource and compilation policy.
It may prefer a compatible same-host replica and wait for affinity for at most
15 seconds; that wait owns no compute claim. If needed, it can relocate and
rebuild on another eligible host. The receipt separates product outcome from
`created`, `reused`, `rebuilt` or `relocated`, with named reason and measured
queue, transfer, source, dependency, compile, test, execution and cleanup
phases. Unknown timing remains unknown.

This proposal is opt-in and not a live-host enrollment. Rollout order is
authority policy, provisioned and positively verified worker storage, worker
profiles, consumer SDK/runtime pin, then wrapper defaults and agent
instructions. Full/coalesced E2E and publishing requests remain outside the
environment lifecycle at every stage. Rollback disables environment
capabilities and drains current writers; it leaves ordinary job submission and
the existing full-test and publication coordinators intact.

### Delegated one-object upload grants (shipped)

The caller-token transfer protocol above stays authoritative for callers and
fenced workers, but a source publisher must not need a caller token (that token
can also submit jobs and read the owner's objects). A principal configured with
`"upload_grants": true` (callers/admins only, default false) mints a grant with
`POST /v1/workloads/upload-grants` `{request_id, digest, size, expires_in_seconds?}`
bound to its own object namespace; the holder streams exactly those bytes with
`PUT /v1/workloads/upload-grants/<grant_id>/objects/<digest>` using the opaque
capability as the bearer. The capability authorizes nothing else. The owner
reads `GET /v1/workloads/upload-grants/<request_id>` (reconciled from the
durable CAS owner/digest/size binding after a lost reply, never from the bytes).
State is capped (4096 grants, 512 unexpired per owner, 8192 audit events; terminal
rows collected after 24 h); only the capability's SHA-256 verifier is stored.
Optional `public_base_url` in the service config sets the host in `upload_url`.
Code: `node-py/livestack_node/workloads/upload_grants.py`; tests:
`test_workload_upload_grants.py`.

### Native workload intent authority adapter (source-proven)

`workloads.service` recovers the real `WorkloadStore`, constructs its
owner-scoped `BlobStore`, and passes both into
`start_for_workload_authority`. With no custom resolver, the factory resolves a
`harmony.workload/1` `{ref, digest, bytes, media}` request from the authenticated
principal's CAS namespace. It enforces `application/json`, a one-MiB maximum,
exact size and SHA-256, valid UTF-8, and a JSON object before invoking normal
WorkloadStore admission. Body `owner` cannot choose a different principal; the
authority's `intent_id` replaces any request key before strict handler,
resource, and input-object checks.

The stream `IntentLedger` owns intent identity and terminal partials.
WorkloadStore owns job and attempt state and emits placement decisions into
its separately bounded decision ledger. `node-py/tests/test_streams_workload_authority_integration.py`
exercises the production factory over isolated framed ingress with real SQLite
and CAS stores. It checks one job/decision on replay, no job or attempt for
invalid or unauthorized references, unavailable-service attribution, and
owner-only durable cancellation. All fixture databases and objects are
temporary; this proof does not start the service, contact production, modify
authority configuration, or affect live jobs. The previously recorded
`spec_resolver_unconfigured` limitation is stale. HTTP remains the bounded CAS
transfer plane and is not a fallback for workload submission or observation.


## Authenticated source-turn joins

`workloads/provenance.py` accepts a closed optional `{v:1,kind,turn_id}` envelope
only for caller/admin principals explicitly granted that kind by
`provenance_kinds` (default empty, at most8 distinct identifiers). The HTTP owner
resolves the existing delegated-owner scope and stamps principal/effective owner;
request fields cannot supply authority stamps, attempt/worker or explanation.
Source-looking advisory labels are refused. Same-key replay with another source
is an idempotency conflict, never relabeling or an implicit replacement job.

Source metadata lives only in nullable `jobs.source_provenance` plus its authority
observation timestamp. It is not copied to permanent spec/payload/labels. The
record is capped at512 encoded bytes and inherits existing active/terminal job
count caps (defaults1000/10000). `Limits.provenance_seconds` defaults86400, must
be finite and between60 and604800 seconds. `provenance.expire`, called by the
store's normal expiry path and idle sweep, clears metadata in one indexed SQL
statement even for retained jobs; retained job data/exemptions are untouched.
Reads run expiry before selecting, so a delayed idle sweep cannot expose an
expired source. The request hash remains an opaque idempotency digest.

The fixed-owner `jobs/changes` reader additionally accepts `source_turn_id`.
The owner/source-turn/update/id index and set-based attempt query avoid per-job
read fan-out; cursor,256-row and30KiB response bounds remain. Source kind/turn/
submitting principal and the current state explanation come from authority rows.
Attempt worker identity comes from authenticated attempts, never source JSON.
Jobs without provenance retain their old projection shape. Deployment is opt-in:
ship authority support, enable the intended producer grant, then enable matching
Jingway wiring and verify the real job/worker path. No grant/config or service
restart is performed by this source change.


Explicitly source-granted caller/admin producers can also use the exact-turn
projection with `source_turn_id` and an optional authorized `owner` filter.
Without an owner it defaults to the producer itself; a delegated owner must
match the existing credential prefix. Producer reads additionally restrict the
original submitting principal and currently granted source kinds. Omitting the
exact turn is refused; another producer's jobs are excluded even under the same
delegated owner/turn. Fixed-owner readers remain fixed and cannot add an owner
query. This lets an application reuse its producer credential without minting a
reader credential per account; it does not enable arbitrary history queries.
