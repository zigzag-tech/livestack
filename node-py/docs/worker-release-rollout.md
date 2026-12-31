# Worker releases: build, verify, roll

Status: operational runbook (2026-10-06). Replaces hand-assembled `cp -a` overlays.

## What a release is

The directory a worker unit puts on `PYTHONPATH`: `<release>/node-py/{LICENSE,livestack_node/**}`
(repo-root `LICENSE`, no tests, no `__pycache__`) plus `node-py/RELEASE.json` (commit and content
hash). It is built from one git commit, never edited in place, and named for it:
`livestack-<sha8>` (the legacy `native-route-...+transfer8g+...` names are retired).

The worker needs only a stock `python3` on `PYTHONPATH=<release>/node-py`: no third-party
package is imported on its startup path (enforced by a test). Release `livestack-70a11344`
alone required pydantic (hosts there carry a `deps-pydantic-*` directory on `PYTHONPATH`);
releases from a later commit do not, and the extra path entry is then harmless.

## Build and verify (any machine with the repo; this does not touch a worker)

    node-py/scripts/build-worker-release.py build <commit> --out /tmp/rel/livestack-<sha8>
    node-py/scripts/build-worker-release.py hash  /tmp/rel/livestack-<sha8>
    node-py/scripts/build-worker-release.py verify BUILT DEPLOYED [--ssh HOST] [--commit origin/main]

`verify` compares per-file sha256 (modes/mtimes ignored), lists files only in one side or changed,
and with `--commit REF` names the commit on REF that holds each deployed copy, or flags
**HAND-EDIT** when none does. Two trees with the same content hash are the same release.

Result of the first run (2026-10-06): the deployed node-f release
`native-route-bbf4d538+hostledger224dce34+keepalivead4f0a45+transfer8g+handlerregistrycc8597a7+toolarge9c89f222`
is NOT main HEAD. It is an older mainline tree (every other file equals an ancestor commit on
origin/main; 5a17385e is the base; 2c818fb3, a7e284ce, ed644165, 6aa65db5 are ancestors of main;
cc8597a7 is the pre-rebase copy of main's a13853a0). Only `workloads/worker.py`, `model.py` and `client.py`
were hand-assembled (6aa65db5's hunks and `transfer_byte_limit()` laid over an older base).
Main now carries everything functional in them, including `transfer_max_bytes` (same key and the same
log line `object transfer ceiling is N bytes`), so a release built from main is a superset. Main also has
platform (macOS/Windows) and task-environment code the deployed release lacks.

## Pull-based self-update (opt-in per worker)

Workers can pull the authority's signed desired release on their own timer instead of being pushed over SSH:
see `worker-self-update.md` (`livestack_node.workloads.self_update`, Ed25519-pinned manifest, safe extraction,
stock-interpreter smoke before switch, idle deferral, `~self-update-release.conf` on Linux / plist PYTHONPATH on
launchd / SCM registry `Environment` on Windows, post-restart health check and automatic rollback). On Windows it
also co-switches an installed `LivestackCompilationVerifier` service's `PYTHONPATH` in the same release so the
worker and verifier never drift launch-contract modules. Self-update publishes plain `livestack-<sha8>` releases;
releases after `70a11344` need no `_deps` on macOS Python 3.9. On Windows `handler-releases` must be writable by the
worker service account (`HandlerPackageStore` verifies effective read/write at startup and fails by name; see
`worker-self-update.md`).

A worker running from a release dir now reports `labels.release` (`livestack-<sha8>`) and `labels.release_commit`
(first 12 hex of commit) in its ordinary `labels` map from `node-py/RELEASE.json` (`worker.release_labels`; an
explicit static/probed label of the same name wins, and labels are capped at 64). Authorities before and after
self-update accept these because they are ordinary labels, and they appear in `GET workers` roster entries so an
operator or reconciler can see which release a worker is actually running. Workers on `unit-autobuild` + rollout
reconciler enforce stay managed by the reconciler by default: self-update skips when `~rollout-release.conf`
exists unless `override_reconciler: true`.

## `transfer_max_bytes`

`worker.json` key, integer 1 .. 8 GiB (the authority object bound), default 2 GiB, applied to every
upload and download of that worker. A handler's `output_max_bytes` still overrides it for that
handler's result artifacts. Workers that move image archives (docker save ~3.6 GiB) set
`"transfer_max_bytes": 8589934592`. Config keys survive a release roll; check `worker*.json` has it
BEFORE the roll (`grep transfer_max_bytes ~/.config/livestack-workloads/worker*.json`) and that the
journal shows `object transfer ceiling is 8589934592 bytes` after.

## Drain and idle rule

Prefer the claims API (owner, mandatory expiry, compare-and-swap):
`cli --config C drain WORKER --until 2026-10-09T06:00Z --reason "roll image handler"` and `... enable WORKER`;
see `worker-claims-and-rollout.md`. The `claim_enabled` file edit below still works and is logged.

Do not restart the authority as part of a worker release. A separate authority
code upgrade is a one-time operation and requires a fully idle window with no
running or cleanup attempts; see `authority-principal-reload.md`. To stop a
worker taking new work: set `"claim_enabled": false` on its
principal in the authority config and reload it (`systemctl --user reload livestack-workload-authority` = SIGHUP; principals reload live, see
`authority-principal-reload.md`). Roll when the worker has NO running attempt (`workload ls`/authority
view; an idle worker needs no drain), restart only that worker's unit, then set `claim_enabled` back
and SIGHUP again. Jobs on other workers are unaffected; the worker unit restart recovers/reconciles
its own state. In practice a quiet gap on the publishing worker rarely appears: do not wait for one,
drain it (claim_enabled false), let the running attempt finish (never kill it), roll, re-enable. Never
roll while `publish.sh` is running a stage on that worker.

## Per-class steps

Common: build + `verify` (sha must match what you stage), stage under a NEW directory name, point the
unit at it, restart, confirm the journal line and one probe job, keep the previous release dir for
rollback (point the unit back, restart).

- node-f e2e-1/e2e-2 (`livestack-workload-worker{,-2}.service`, user units): copy release to
  `~/.local/share/livestack-workload-releases/livestack-<sha8>`; edit the highest-numbered drop-in that
  sets `PYTHONPATH` (`70-handler-release-registry.conf`, then remove superseded 30/50/60 PYTHONPATH
  lines, they are overridden anyway); `systemctl --user daemon-reload && systemctl --user restart <unit>`.
- node-f-release (`livestack-workload-worker-release.service`, still `...+transfer8g`): same, but ONLY
  after draining as above; it carries publishes. Verify the stage is idle first.
- node-c-wsl (lacks transfer8g and 6aa65db5): same as node-f on the WSL unit; add
  `transfer_max_bytes` to its worker.json first. The native Windows worker follows `windows-worker.md`
  (stage under `C:\yakgrid\releases\livestack-<sha8>`, never in place).
- node-a-stager: same as node-f for its unit; add `transfer_max_bytes` if it moves images.
- Mac Lima guest (node-b-yakgrid): inside the guest as node-f (Linux systemd); the macOS
  host-pressure worker is separate and unchanged.
- Checkout-based hosts (node-d and others running from `~/livestack`): `git -C ~/livestack pull
  --ff-only origin main` then restart the worker unit. The checkout IS the release, so drain first and
  restart only when idle; prefer switching them to a built release dir for reproducibility.

## macOS Apple worker (node-b-apple, launchd, Xcode Python 3.9)

Runs `/usr/bin/python3` (3.9) as launchd job `io.livestack.yakgrid-worker.node-b-apple`
(`~/Library/LaunchAgents/<label>.plist`, PYTHONPATH is the only release pointer). Code must stay 3.9
compatible (`tests/test_py39_traceback_form.py` guards one known trap). Release dir name is
`livestack-<sha8>+py39<depshash>`: the plain release plus a `node-py/_deps` copy of the py39 pydantic
wheels (copy `_deps` from the previous `+py39...` dir; the suffix names that deps set).

    node-py/scripts/build-worker-release.py build <commit> --out /tmp/rel/livestack-<sha8>
    rsync -a /tmp/rel/livestack-<sha8>/ ubuntu@<mac>:.local/share/livestack-workload-releases/livestack-<sha8>+py39<h>/
    ssh ubuntu@<mac> 'cd .local/share/livestack-workload-releases && cp -a <old>/node-py/_deps <new>/node-py/_deps'

Roll (only when the roster shows the worker IDLE and the queue has no Apple job):

1. `cli drain node-b-apple --ttl 7200 --owner <you> --reason ...`; confirm roster `IDLE`.
2. Back up: `cp <plist> <plist>.bak-pre-<sha8>`; keep the old release dir.
3. `sed -i '' s#<old release>#<new release>#` in the plist, `plutil -lint`, then
   `launchctl bootout gui/$(id -u)/<label>; launchctl bootstrap gui/$(id -u) <plist>`.
4. Verify roster: connected, ELIGIBLE, 5 handlers; `worker.log` (not launchd.stderr.log, which is
   append-only history) has no new `PermissionError`; `cli enable ...`.
Rollback: restore the plist backup and bootout/bootstrap again (when idle).

Known limit (2026-10-11): the registry hands every worker the single default release per handler id,
without regard to platform. Generation 73's `benchday.compilation.flutter-check.v1` package is
`linux/x86_64`, so the darwin/arm64 Mac refuses it (`handler_runtime_platform_mismatch`) and stays on
its old `benchday_apple_handler_release`. Fix needs per-platform defaults in `handler_registry.desired`
or the Mac not advertising that handler.

## Root compilation verifier SDK: check it in the same step as a roll

The root `yakgrid-compilation-*` verifier runs its own copy of the launch contract, installed at
`/opt/livestack-compilation/verifier-sdk-<hash8>/livestack_node` and selected by the per-unit drop-in
`/etc/systemd/system/yakgrid-compilation-<slot>.service.d/zz-sdk-<hash8>.conf` (`PYTHONPATH=`). A
worker release roll does not touch it. After staging the new release and before restarting a worker run,
on the worker host:

    python3 node-py/scripts/build-worker-release.py verifier-drift \
        ~/.local/share/livestack-workload-releases/livestack-<sha8> /opt/livestack-compilation/verifier-sdk-<hash8>

Exit 0 (`VERIFIER SDK CURRENT`) means the launch-contract modules (`launch_contract`, `launch_verifier`,
`launch_guard`, `compilation_policy`, `windows_proc`, `darwin_proc`) are byte-identical, nothing to do.
Exit 1 names the modules that differ: build a new SDK from the release (same layout as the old one,
root-owned, 755/644), install it as `verifier-sdk-<newhash8>`, point the drop-ins at it, `daemon-reload`, and
restart each verifier at idle (never while an attempt of that slot is running). Rollback is the drop-in.

Measured 2026-10-12: release `livestack-fd17f036` (b27b40b7) against `verifier-sdk-8923e025` is CURRENT
(contract modules unchanged since 169548f4); `livestack-1220da12` against the same SDK DRIFTS in
`launch_verifier`/`launch_guard`/one more. So the 2026-10-11 CPU-peak roll did not strand the verifier.

Diagnosing a launch refusal: the guard's `compilation_launch_refused ... reason=` line now carries the
detail. `compilation_registry_untrusted: <path>: directory <d> has uid N mode M` or `file has uid ...` names
the failed ownership/mode check (a uid of 65534 means the caller sees root-owned files through a user
namespace); `compilation_verification_unavailable: <ExceptionType>: <text>` names the failed hop (a socket
`TimeoutError` is the verifier's authority hop, see the benchday `yakgrid-worker-enrolment.md`).
