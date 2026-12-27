## ADDED Requirements

### Requirement: Authority serves an Ed25519-signed desired worker release manifest and content-addressed bundles

The authority SHALL serve an authenticated desired worker release manifest signed with a dedicated release Ed25519 key over canonical JSON bytes, and stream its content-addressed tarball. The private key SHALL live in a mode 0600 file and never be logged. `bundle_url` SHALL be a relative content-addressed route on the same authority. Atomic manifest replacement SHALL be visible without an authority restart.

#### Scenario: Worker reads desired manifest and downloads exact bundle
- **WHEN** an admin publishes a valid release bundle and an authenticated worker GETs `worker-releases/current` and then `bundle_url`
- **THEN** the manifest verifies under the authority's release public key and the streamed tarball matches `bundle_size` and `bundle_sha256` exactly

#### Scenario: Unpublished manifest and non-admin publish are refused with distinct codes
- **WHEN** `worker-releases/current` is read before any publish, or a non-admin principal attempts `POST worker-releases/publish`
- **THEN** the first returns 404 `worker_release_not_published` and the second returns 403 before consuming the request body, leaving any existing current release unchanged

### Requirement: Release bundle retention and upload validation are bounded

The authority SHALL retain at most the configured number of release bundles (default 3, allowed 1..10) and SHALL never prune the bundle named by the active manifest. Only deterministic tarballs of regular files/directories under `node-py/` whose contents match their `RELEASE.json` commit and `content_hash` SHALL be published.

#### Scenario: Publishing beyond retention count prunes non-active bundles only
- **WHEN** more than `max_bundles` bundles are published (or an active bundle has an older mtime than non-active bundles)
- **THEN** stored bundle count never exceeds `max_bundles`, the active bundle is still downloadable, and pruned bundle shas return 404

#### Scenario: Malformed or mismatched tarball is refused atomically
- **WHEN** an admin uploads a tarball containing `..` or absolute paths, symlinks/hardlinks/devices, or a `RELEASE.json` mismatching the requested commit or its own content hash
- **THEN** publish fails with 400 and `current.json` and the bundle count are unchanged

### Requirement: Worker verifies pinned signature, size and sha256, and smoke-tests staged code before switching

Self-update SHALL require a pinned release public key unless `trust_on_first_use` is true. Before switching it MUST verify manifest signature, exact bundle size and sha256, safe tar extraction (regular files under `node-py/` only), `RELEASE.json` commit plus on-disk `content_hash`, and a `-B` import smoke of `worker` and `input_cache` under the staging PYTHONPATH. Pre-switch failures SHALL leave the running service untouched and exit non-zero.

#### Scenario: Signature or key mismatch refuses before download or switch
- **WHEN** the manifest signature does not verify under the pinned key, envelope `public_key` differs from the pin, or config pin disagrees with the stored pin file
- **THEN** self-update records a named failure, downloads nothing, restarts nothing, and exits non-zero

#### Scenario: Size/hash mismatch or smoke failure never switches
- **WHEN** the downloaded tarball size or sha256 differs from the signed manifest, or the staged smoke import fails
- **THEN** the running service is not restarted and its pointer is not changed, staging directories are removed, `state.json` stays <=64 KiB and records the failure

### Requirement: Self-update never interrupts a running attempt and serializes itself with a PID lock

Self-update SHALL verify idle from local `active.json` and authority `worker-status` (never via self-drain POST) and defer `worker_busy` with exit 0 when busy or `idle_unknown_authority_unreachable` when idle is unknown. Its PID lock SHALL never steal a live owner and SHALL steal dead owners. By default it SHALL defer on reconciler `~rollout-release.conf` and on Linux exclusive device fences or unknown fence state.

#### Scenario: Busy worker defers cleanly
- **WHEN** `active.json` exists or authority `worker-status` reports running attempts for this worker
- **THEN** `--once` exits 0 with `deferred: worker_busy`, records the deferral in `state.json`, and issues no restart and no POST

#### Scenario: Dead lock owner stolen, live lock owner respected
- **WHEN** a lock file names a dead PID versus a live PID
- **THEN** the dead owner's lock is reclaimed and the live owner's lock is left untouched with a `deferred: lock_held` result

### Requirement: Topology-correct switch, post-restart health verification, automatic rollback and bounded local retention

Self-update SHALL switch the OS release pointer (Linux `~self-update-release.conf`, launchd plist PYTHONPATH via bootout/bootstrap, Windows SCM registry PYTHONPATH + probe argv from backup) from a separate updater unit. It SHALL save a durable `pending` receipt before restart, restore the previous pointer and backup on failed health (recording `rolled_back` or `rollback_failed`), and keep at most active + previous + 1 local release dirs.

#### Scenario: Healthy switch updates pointer and prunes old release dirs
- **WHEN** a new signed release passes download, extract and smoke checks and the restarted worker becomes healthy
- **THEN** the OS pointer names the new release's `node-py`, the worker reports the new `labels.release`, and at most 3 release dirs remain including active and previous

#### Scenario: Failed health check restores previous pointer
- **WHEN** the restarted service fails to become healthy before `health_timeout_seconds`
- **THEN** self-update restores the previous drop-in/plist/registry and backed-up config JSON, restarts the service, and records `rolled_back` with non-zero exit
