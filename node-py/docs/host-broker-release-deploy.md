# Host and fleet broker: pinned release deploy (cherry-pick recipe)

Status: operational runbook (2026-10-14).

On node-a, `livestack-hostd.service` (:8799, host broker) and `livestack-fleetd.service`
(:8801, fleet broker) run from pinned release directories under
`~/.local/share/livestack-releases/<name>/node-py`, selected by `Environment=PYTHONPATH=...` in
`/etc/systemd/system/livestack-{hostd,fleetd}.service.d/`. The drop-in `zz-sensenova-admission.conf`
sorts last, so its PYTHONPATH wins in both units. `main` is far ahead of the pinned base
(`sensenova-base-16575876`), so a single change is deployed by cherry-picking it onto that base:

    git worktree add --detach /tmp/ls-<name> e9fc3ce7      # the currently pinned base
    git -C /tmp/ls-<name> cherry-pick <sha>                # then run the change's tests
    mkdir -p ~/.local/share/livestack-releases/<name> && cp -a /tmp/ls-<name>/node-py ~/.local/share/livestack-releases/<name>/
    # back up zz-sensenova-admission.conf for each unit (outside the .d directory), then change only its
    # PYTHONPATH line (sed on that line), daemon-reload, restart hostd, wait for /fleet, then fleetd.

Roll back by restoring the backed-up drop-ins, `daemon-reload` and restarting. Release dirs are
never edited in place. Remove the worktree afterwards (`git worktree remove`).

## Deployed: measured footprints survive the peer fold and charge residents (9810fe98, 06f04208), 2026-12-05

xc-tower-ubuntu runs two yakgrid-llm nodes that both offer `flash_next`, one per card. Two faults let a small
OCR unit evict the warm critic on card 0:

- `aggregate_units` folded the two reports into one unit whose source read `declared+strata-startup`, so the
  2 GB device reserve came back on the card that had measured it. A unit now carries `measured_on` (the
  devices whose peer measured it) and the reserve is waived on those only (9810fe98).
- A resident one-card unit was charged its declared footprint (OCR: 3.22 GB) instead of the measured
  `footprint_by_cards[1]` (0.46 GB) it was admitted on, so step 0 relieved "over-budget pressure" 5 s
  later by evicting `flash_next` (06f04208).

Release `hostd-main-06f04208` = main at 06f04208, built with `git archive 06f04208 node-py` (not a
cherry-pick: xc-tower's hostd tracks main). Selected by the drop-in tracked in xc-setup,
`config/machines/xc-tower-ubuntu/yakgrid-brokers/livestack-hostd.zzzzzzz-reservation-ledger.conf`
(xc-setup 4bf694e). Proof: warm `flash_next` on card 0 (header `x-yakgrid-routed` to stay on :8178),
`POST :8799/admit` for `perceive_paddleocr_v6_medium`; both stay resident with no `[hostbroker] evict`
line until the node's own 180 s idle unload. A `git pull` of `~/livestack` does not change hostd here.

## Deployed: peer pruning (commit 028330a8), 2026-10-14

Release `peer-prune-52cb362f` = base `e9fc3ce7` + 028330a8 (only `hostbroker.py`, `hostd.py`,
`membership.py` and `tests/test_membership.py` differ from the base). Peers unseen for more than
24 h are forgotten, seeds included (`DEFAULT_PRUNE_AFTER_S`; `LIVESTACK_PEER_PRUNE_SECONDS`
overrides, `0`/`off` disables, a bad value refuses to start; the daemon sets `prune_seeds` whenever
pruning is on). Startup logs `[hostd] peer prune window: 86400s`. A pruned seed returns at the next
broker start; a registered peer returns when it announces. The previous release is
`sensenova-base-16575876`.

## Deployed: inpainting through YakGrid (commits ac8a1cde, c287abb7), 2026-11-02

An image request that sends `init_image` and `mask_image` is task=inpaint (derived by the contract, with the
specialist requirement `inpaint: true`); the FLUX.2 Fun Union unit serves it with the controller it already loads.

- Fleet broker (planner): release `admit-wait-on-regional-3ea2476f-depth-specialist-2ce0c3c6-inpaint-b1da9c93` =
  the previous release plus ac8a1cde's `requirements.py` (a unit attribute listing values offers each) and its
  `_specialist_only` change (`inpaint` joins `ocr`/`depth_guide`; a unit holding several specialist capabilities is
  served by demand naming any of them), applied by hand where the release's comment differed. Its planner and
  requirement tests plus the two new ones passed in the release before the switch. Drop-in
  `livestack-fleetd.service.d/zzzz-depth-specialist.conf`; backup `/etc/systemd/system/zzzz-depth-specialist.conf.fleetd.before-inpaint-20261102`.
- Image gateway and the FLUX.2 depth unit: release `imagegen-20261102-724ec228` (main at c287abb7). Gateway drop-in
  `yakgrid-image-gateway.service.d/50-depth-units.conf` (backup `/etc/systemd/system/50-depth-units.conf.gateway.before-inpaint-20261102`);
  process-node config `~/.local/share/yakgrid-process-node/yakgrid-image-flux2-depth.json` now points there and its
  unit declares `task: [text_to_image, inpaint]` and `inpaint: true` (backup beside it, `.before-inpaint-20261102`).

Roll back by restoring the three backups, `daemon-reload`, and restarting `livestack-fleetd`,
`yakgrid-image-gateway` and `yakgrid-image-flux2-depth`. The SDXL and Qwen image units are unchanged.

## Pending deploy: device leases released across reboot (branch agent/lease-boot-expiry), 2026-11-02

`DeviceLeaseStore` stamps leases with hostd's `time.monotonic` clock, which restarts near 0 at reboot. After
node-a rebooted on 2026-11-01, two yakgrid-image leases from the previous boot (expires_at ~2192059
against an uptime of ~200 s) stayed `exclusive`, blocking admission and a deploy guard, and were released by hand.
Leases now record the kernel boot id (`/proc/sys/kernel/random/boot_id`), and opening the store (hostd start)
releases every active lease from another boot with `reason = previous_boot`. Rows from before this change have
no boot id and are released at the first start, so deploy while `GET /status` shows no `device_leases` held.
**Not yet deployed: node-a needs a hostd deploy** (only `device_leases.py` changed; cherry-pick onto the
pinned release as above and run `tests/test_device_leases.py`).

## Deployed: process-node `units_probe` on the polytts facades of node-g and node-h (70e052e3), 2026-11-23

Both nodes announced only `voxcpm` by a hand-edited `units` list; nothing stopped a re-added row for an
engine with no model files (cosyvoice, dots, qwen are absent on both). Now the facade runs polytts's
`python engines.py` at start and drops what it does not name (`docs/process-node-units-probe.md`).
Backported with `scripts/backport-process-node-units-probe.py`, each on its own base:

| host / unit | base release | new release |
|---|---|---|
| node-g `polytts` | e2fb4bbace24e144 | a0b570feb264e6ab |
| node-h `polytts` | e2fb4bbace24e144-holds-stale | f32cccd7f18b2b8e |

- `~/polytts` on both moved to polytts b34c5b2 (detached, as before). `polytts.json` gained
  `units_probe` (backup `polytts.json.bak-20261123-probe`); drop-in backup
  `/etc/systemd/system/zz-yakgrid-process-node.conf.polytts.before-units-probe-20261123`. polyasr on the
  same hosts stays on its old release. Restarted while idle (no polytts process on the GPU, `in_flight 0`).
- After: `GET :8801/fleet` lists `voxcpm` alone for both `:8100` nodes. Positive test on node-g: a
  `dots` row added to the config was dropped at start (`unit dots not offered: ... not in the local
  Hugging Face cache`), then removed again.
- Roll back one node: restore the drop-in backup, `daemon-reload`, restart `polytts`.

## Deployed: a door that said `started` keeps reading while it admits (PR #35), 2026-11-17

Fault (2026-11-17 14:05 CST, owner dictation in Nanjing via `hto-histo-na`). The facade answered `started`,
then blocked in admission while a cold worker loaded and read nothing. The client's 25-chunk unacked window
filled, 25 of 134 chunks left the phone, and the session fell back to batch. The fix is main `a61f1b15`. Deployed
releases get it by backport, each on its own base, as with the hold-leak roll:

| host / unit | base release | new release | how |
|---|---|---|---|
| node-a `polyasr` | device-busy-dd5e748c (= main's file at eeb59ca6) | 49879c50917cbe01 | main's diff applied |
| node-d `polyasr` | e2fb4bbace24e144 | 4d15a23c331a22bd | `scripts/backport-process-node-read-while-admitting.py` |
| node-b `io.zigzag.polyasr` (launchd agent) | stale-resident-6f5f19fe | 2eab98b6829a011c | same script |

- node-a was switched 2026-11-17 07:54 UTC, idle (`in_flight 0`). Drop-in backup
  `polyasr.service.d/zz-yakgrid-process-node.conf.bak-before-read-while-admitting-20261117T075406Z`.
  Live check, cold worker, 10 s clip at real-time pace: all 126 chunks acked during the load and the stop
  was sent at 10.6 s with `ack_seq` 125. The same test on the unpatched node-d got its first ack at
  10.8 s (worker up) and could only finish sending at 19.4 s.
- node-d was switched 2026-11-17 09:07 UTC by 管家 from an admin hop.
  `/etc/sudoers.d/zzzz-shutdown-loop-guard` denies the agent `systemctl` and was left in place. It was idle
  (`in_flight 0`, no client on :8766). Drop-in backup
  `/etc/systemd/system/zz-yakgrid-process-node.conf.polyasr.before-read-while-admitting-20261117T090708Z`.
  Commands: `/home/ubuntu/handoffs/polyasr-zt0-restart-20261117.md`.
  Live check from node-e, cold worker, same 10 s clip: first ack at 102 ms, all 126 chunks acked, stop at
  10.29 s (`ack_seq` 125), final at 10.73 s with the full text. Before, on the unpatched release: first ack at
  10.78 s, stop at 19.44 s, final at 19.89 s.
- node-b was switched 2026-11-17 08:31 UTC, idle, by editing `ProgramArguments` in
  `~/Library/LaunchAgents/io.zigzag.polyasr.plist` and reloading it with `launchctl bootout` + `bootstrap gui/<uid>`.
  Backup: `~/Library/LaunchAgents/backups/io.zigzag.polyasr.plist.before-read-while-admitting-20261117T083128Z`.
  Live check from node-e, cold worker, 10 s clip: first ack at 70 ms, all 126 chunks acked, stop at 10.26 s,
  final 1.1 s after the stop. The router still places China sessions on the Mac. (The Mac's MLX Qwen drops the
  last ~1.5 s of this artificial four-times-repeated clip on WARM runs too, so that is the engine, not this change.)
- Roll back one unit: restore its backup drop-in, `daemon-reload`, restart it. On the Mac: restore the plist,
  then `launchctl bootout gui/$(id -u)/io.zigzag.polyasr` and `launchctl bootstrap gui/$(id -u) <plist>`.

## Deployed: process-node holds cannot leak (commit 1224ba7a), 2026-11-03

Not a hostd change: the fix is in the process-node facade, `process_node.py`. Facade releases live in
`~/.local/share/yakgrid-process-node/releases/<first 16 hex of the file's sha256>/` (the file plus
`mesh_outbound_py/`, copied unchanged from the previous release), selected by `ExecStart` in each unit's
`<unit>.service.d/zz-yakgrid-process-node.conf`.

- **polyasr** (`mesh://livestack/tower-asr-1`, 8766/8767): release `b1c2dbe83851f6ef` = `cfb288cc9d14c9ea`
  (identical to main's file at 1bcd7285) + 1224ba7a. Drop-in backup
  `/etc/systemd/system/zz-yakgrid-process-node.conf.polyasr.before-hold-leak-20261103`. Restarting the facade
  stops its worker (it lives in the facade's cgroup); it was idle (`active_requests 0`), and starts again on the
  next admission. After the switch `GET :8799/status` shows asr/align/diarize `busy: false`, facade
  `load.in_flight 0`, and the image gateway's queued exclusive lease on `4bac2869` was granted.
- Every other facade was rolled the same day; see the next section. A leaked hold shows as `load.in_flight > 0`
  on `GET <facade>/livestack/capability` over a worker that reports nothing in flight; restarting that facade
  clears it.

Roll back: restore the backup drop-in, `daemon-reload`, restart `polyasr`.

## Deployed: a busy tenant waits within the caller's window (commit 90aeef3b), 2026-11-03

hostd on node-a runs release `busy-wait-6190c349-on-admit-fifo-e9edbd61` = the previous
`admit-fifo-e9edbd61-on-exclusive-queue-426851de` plus 90aeef3b's `hostbroker.py` and `device_leases.py`
(applied as a patch; its exclusive tests and `test_device_leases.py` pass against the release, apart from the
boot-id and device-hold tests whose features that release predates). Drop-in `zzz-exclusive-device-leases.conf`;
backup `/etc/systemd/system/zzz-exclusive-device-leases.conf.hostd.before-busy-wait-*`. Deploy/rollback script:
`~/.local/share/livestack-releases/deploy-busy-wait.sh [--rollback]` (waits for no active lease and no open
:8211/:8227 request). Only hostd restarted; the image gateway already passed `yakgrid_wait_s` as `queue_wait_s`.
The boot-id lease change (agent/lease-boot-expiry, above) is still NOT in this release.
Restarting hostd also restarts `polyasr.service` (seen at 02:49:56 and 03:01:48): drop-in
`polyasr.service.d/99-yakgrid-demand-policy.conf` has `Requires=`/`BindsTo=livestack-hostd.service`, so treat a
hostd restart as an ASR restart too and pick a moment polyasr is idle.

## Deployed: hold-leak fix on every other facade (1224ba7a backported), 2026-11-03

Each facade stayed on its own release with only 1224ba7a applied, by `node-py/scripts/backport-process-node-holds.py`
(it asserts the shape it edits and refuses anything else). None was moved to main's facade. The new release
dir is `<sha16 of the patched file>` with the base release's `mesh_outbound_py/` copied unchanged. Before
the switch, each patched file was run against a real uvicorn server with the tower's library versions
(starlette 1.10, uvicorn 0.43). The case is an HTTP client leaving mid-response while the facade lock is
held: every base release leaked one hold there and every patched one held none. Each unit was rolled only
when idle (`in_flight 0`, no unit busy). Its unit file or drop-in is backed up as
`<file>.<unit>.before-hold-leak-20261103`. Drop-ins are backed up to `/etc/systemd/system/`, and drama3's to
`~/.config/systemd/user/`.

| unit | base release | new release | switched in |
|---|---|---|---|
| polytts, yakgrid-deepseek-ocr2 | e2fb4bbace24e144 | 5becb83f6f59ab10 | `<unit>.service.d/zz-yakgrid-process-node.conf` |
| yakgrid-glm-ocr, -hunyuan-ocr, -paddleocr-v6, -paddleocr-vl, -perception, -sam21, -sensenova-0 | 3e4360c1bbc9b020 | 31dc6bc1ea08cfcd | same |
| yakgrid-image | image-wait | 5619d4e8d1e093c4 | same |
| yakgrid-image-sdxl-depth, yakgrid-image-flux2-depth | depth-lease | 4ba2ae7f23aa9fe6 | the unit file itself (no drop-in) |
| yakgrid-polytts-drama3-unconditioned (**user** unit, `systemctl --user`) | admit-wait | d446ef9c9bbbe746 | `~/.config/systemd/user/<unit>.service.d/zz-yakgrid-process-node.conf` |

- `admit-wait` had been edited in place (`process_node.py.before-engine-route` sits beside it). Its read-only
  `attach()` path, used to poll an existing job, now takes a hold token too.
- `yakgrid-image-flux2-depth` serves the histo history-scroll inpainting. It was rolled last, at 02:50:05,
  between sections, with `~/histo-scroll/PAUSE` set (the chain stops on a failed request and checks PAUSE
  before each take). PAUSE was removed at 03:02:01, after the hostd switch below.
- After the roll, all 14 facades report `in_flight 0`, every unit `busy: false`, and no worker running.

Roll back one unit: restore its backup, `daemon-reload` (`--user` for drama3), restart it. Restarting a
facade stops its worker.

## Deployed: hostd mesh:// announce is a named 503 (dd8b8ed9, 1bcd7285), 2026-11-03

Release `busy-wait-6190c349-on-admit-fifo-e9edbd61-meshlink-503-f5cd4793` is the busy-wait release, unchanged,
plus those two commits hand-applied: `hostd.py` hunks, `mesh_peer.py`, new `meshlink_runtime.py`,
`tests/test_meshlink_runtime.py`. The busy-wait release itself is recorded by the exclusive-503 change. On the
tower, with hostd's venv, `tests/test_meshlink_runtime.py` passed (7). A TestClient `POST /peers mesh://…` without
`LIVESTACK_RELAY_CAP_KEYS` answered 503 `mesh_relay_unconfigured`. The drop-in is
`livestack-hostd.service.d/zzz-exclusive-device-leases.conf`, backed up as
`/etc/systemd/system/zzz-exclusive-device-leases.conf.hostd.before-busy-wait-meshlink-20261103`. hostd was
restarted once, at 03:01:48 (up 03:01:50), with no lease or image connection open. The process's PYTHONPATH
is the new release, `GET /status` carries `meshlink`, and a mesh:// announce now logs one
`[hostd] POST /peers refused … mesh_relay_unconfigured` line, not a 500 and a traceback.
`LIVESTACK_RELAY_CAP_KEYS` is still unset on this host, so mesh:// peers stay unregistered by design.

## Deployed: a lease holder's work never waits for its own waiters; a gone caller holds no GPU (b30d1e56, 97173b45), 2026-11-03

The incident and the rules are in YAKGRID.md, under "A lease holder's work never waits for its own waiters". Two steps:

- **Hotfix, 13:10:17 (tower time):** hostd release `holder-first-8deb82f6-on-busy-wait-meshlink-503`. It is the
  busy-wait + meshlink-503 release plus b30d1e56's one `hostd.py` hunk. Deployed by
  `~/.local/share/livestack-releases/deploy-holder-first.sh [--rollback]`; the drop-in backup is
  `zzz-exclusive-device-leases.conf.hostd.before-holder-first-*`. This was done mid-deadlock, while an
  abandoned request held both leases, because no quiet moment would come. The stop took 90 s: uvicorn waited
  for open long-polls, then systemd SIGKILLed hostd. Both waiting requests got a 503 and retried. The
  holder's leases survived the restart, and it released them when its job ended (13:21:47). Until the next
  deploy, 19 FLUX jobs from the chain and the node-e geo flythrough ran back to back, about 22 min each,
  with no gap. The two 503s in that time were callers whose own windows ran out in the line.
- **Full deploy, 21:53:35:** `~/.local/share/livestack-releases/deploy-hangup.sh [--rollback]`. It waited
  for no active lease and no open :8211/:8227/:8766/:8767 connection, with `~/histo-scroll/PAUSE` set from
  20:53 to 21:54. hostd release `caller-gone-on-holder-first` is the holder-first release plus 97173b45's
  `hostd.py`/`hostbroker.py` hunks. Image gateway release `imagegen-hangup-20261103` is
  `imagegen-20261102-426851de` plus 97173b45's `gateway.py`/`client.py`/`transport.py` hunks; one
  `client.py` hunk was applied by hand because that release's docstring differs. Backups:
  `zzz-exclusive-device-leases.conf.hostd.before-hangup-*` and `50-depth-units.conf.gateway.before-hangup-*`.
  polyasr restarted with hostd while idle. Before the switch, the new tests ran against both releases with
  the tower's venvs: gateway 86 passed; hostd all passed except the three boot-id tests, whose feature this
  release predates, and the end-to-end cancel test, whose client half is in the gateway release.
- **Seen live before the full deploy:** the geo flythrough's 4 h `timeout` killed it at 21:06 while its
  request queued. The old gateway still served that request (rows 258/259, 21:09–21:31), a FLUX job for
  nobody.
- **Verified after it:**
  - A FLUX request whose client hung up 40 s into its wait (21:55:53) left no open connection from the
    gateway to hostd, and it never got a lease row, though it was ahead of the next request in line.
  - A second two-device request sent at 21:56:44 overlapped the chain's. It queued, ran after the chain's
    job (rows 264/265, 22:18–22:40) and returned 200 with lease evidence in profile order. The chain's next
    request took over at 22:40:04.
  - Every request now takes `4bac2869` first (sorted order).

Roll back: run `deploy-hangup.sh --rollback` (back to the holder-first hostd and the old gateway), then
`deploy-holder-first.sh --rollback`.

## Deployed: busy tenant through a drain, boot-id store, heartbeat that rides out a stall (d43ada11, 007ad651, 575c4655), 2026-11-04

These fix the morning's four 503s; see YAKGRID.md, "Four 503s in one morning".

- hostd release `busy-tenant-bootid-on-caller-gone`: `caller-gone-on-holder-first` plus d43ada11's `hostbroker.py` hunk and 007ad651's `device_leases.py` (the boot-id store, previously recorded above as pending). Image gateway release `imagegen-heartbeat-20261104`: `imagegen-hangup-20261103` plus 575c4655's `client.py` hunk.
- Deployed by `~/.local/share/livestack-releases/deploy-busy-tenant.sh [--rollback]` at 10:57:08 (tower time). The script waited for no active lease and no open :8211/:8227/:8766/:8767 connection; `~/histo-scroll/PAUSE` was set from 10:52 to 10:57. Drop-in backups: `*.before-busy-tenant-*`. polyasr restarted with hostd.
- Before the switch, the tests ran on the tower with its venvs. hostd: 42 passed, including every boot-id test and the new busy-tenant test. The one failure was the end-to-end cancel test, whose client half is in the gateway release. Gateway: 87 passed, including the new heartbeat test.
- After the switch, the chain's next take (10:58) holds both leases (rows 319/320), stamped with the tower's real boot id `7b2eab2d-…`. A same-boot open of the store by any main-code process is now harmless.

Roll back: `deploy-busy-tenant.sh --rollback` (back to `caller-gone-on-holder-first` and `imagegen-hangup-20261103`).

## Deployed: stale-resident grants (2087f9aa), 2026-11-06

**Symptom:** qwen text-to-image requests got 503 "YakGrid grant did not warm this provider".

**Cause:** at 12:45:28 (tower time) hostd evicted `qwen_image_2512` to make room for drama3. The yakgrid-image facade finished the job it was running and stopped the worker at 12:45:32. hostd's snapshots in between still saw qwen resident, and hostd remembers a resident unit for 90 s (`residency_grace_s`). So from 12:45:38 to 12:46:37 it granted eight qwen icon requests as "resident" without dispatching a warm (decision ledger: `grant … resident; measured free 25 GB`), and the facade refused each one. 2087f9aa was already on main; this deploy puts it on the tower.

**Releases:**
- hostd: `stale-resident-6f5f19fe-on-device-busy`, which is `device-busy-dd5e748c` plus 2087f9aa's `hostbroker.py` hunks (`authoritative_absent`, `absent=`).
- yakgrid-image facade: `c1761ed3ec8f29b5`, which is `5619d4e8d1e093c4` after `node-py/scripts/backport-process-node-stale-resident.py`. The residence report now says `residence_authority: owner`, and `begin()` warms under a stale grant. `mesh_outbound_py/` was copied unchanged.

**Tests, run on the tower with its venvs:**
- 2087f9aa's hostbroker test fails on the old release and passes on the new one (95/96; the one failure is the device-hold test, a feature this release predates).
- Its two facade tests, run against each facade file, fail on the old file and pass on the new one. The two other failures fail on both files; they test features these releases predate.

**Deploy:** `~/.local/share/livestack-releases/deploy-stale-resident.sh [--rollback]` at 13:13:05. It waits for no active lease, no open :8210/:8211 connection, and nothing in flight on polyasr or drama3; it reads `load.in_flight` there, because the speech router keeps idle keep-alive connections. `~/histo-scroll/PAUSE` was set from 13:12 to 13:13. The backups are `*.before-stale-resident-*` in `/etc/systemd/system/`. After the restart, `GET :8210/livestack/residence` carries `residence_authority: owner`. The other facades are unchanged; the hostd half alone stops the stale grants for them once they report owner authority, which they do not yet.

## Deployed: a cut image request stops its GPU work before its leases go (commit 9ddd9cfe), 2026-11-07

On node-a at 09:08:38 (FLUX facade) and 09:08:58 (gateway) EST, each hand-applied onto the release it ran:

- Image gateway: `imagegen-principals-20261107-cancel-bd05436d` (= `imagegen-principals-20261107` + 9ddd9cfe's
  `gateway.py`), drop-in `yakgrid-image-gateway.service.d/70-cut-holds-leases.conf`.
- FLUX.2 facade: process-node release `31f56b6053018fe7` (= `4ba2ae7f23aa9fe6` + 9ddd9cfe's proxy change, applied
  by hand because that release predates main's `begin`), drop-in `yakgrid-image-flux2-depth.service.d/70-cut-reaches-worker.conf`
  overriding `ExecStart`.
- FLUX.2 worker: `imagegen-20261102-724ec228-cancel-bd05436d` (= `imagegen-20261102-724ec228` + 9ddd9cfe's
  `worker.py`, `runtime.py`, `flux2.py`, `sdxl.py`), set as `PYTHONPATH` in
  `~/.local/share/yakgrid-process-node/yakgrid-image-flux2-depth.json` (backup `.before-cancel-bd05436d`).

The imagegen tests pass against the gateway and worker releases. The facade release passes the new cut test, where
the old release fails it, and fails nothing else that the old release passes. `stop_when` gives the tower's
VideoX-Fun `Flux2ControlPipeline` its `callback_on_step_end`. Script:
`~/.local/share/livestack-releases/deploy-image-cancel.sh [--rollback]`. It waits for no active lease and no open
:8211/:8217 request, and restarts the FLUX facade (which also ends its worker) and then the gateway. The SDXL depth
unit is unchanged.

## Deployed: FLUX.2 split over both 3090s, GPU only (1aa91c9d, 21cda1ba), 2026-11-28/29

On xc-tower (EST). The depth unit `flux_2_dev_depth_int8` no longer names a card: it declares `max_devices: 2`,
`device_candidates: "auto"` and `offload.strategy: granted`, and YakGrid picks the cards and each card's share.
A cold load takes about 8 min (quantizing the bf16 checkpoint to INT8 on the CPU, then mapping it onto the
cards). After that a 576x1024, 50-step picture takes about 3.5 min: about 65 s encoding the prompt (the text encoder
streams through the GPU) and about 3 s per step. Before this, one picture took over an hour on CPU offload and never
finished inside a 20-minute wait.

Releases, each a copy of what ran with the commits applied by hand (`~/span-b3677b0c/*.py` did the patching):

- hostd `span-hostd-b3677b0c-hostclaim`, fleetd `span-fleetd-b3677b0c-hostclaim` (the fleetd copy reads
  `device_leases` with getattr, because that release's WorldState lacks it). Drop-ins:
  `livestack-hostd.service.d/zzzz-span-placement.conf` and `livestack-fleetd.service.d/zzzzzz-span-placement.conf`.
- Image gateway `span-gateway-b3677b0c`, drop-in `yakgrid-image-gateway.service.d/96-span-placement.conf`, with config
  `~/yakgrid-image/gateway-span-b3677b0c.json` (FLUX removed from `exclusive_units`).
- FLUX facade: process-node release `a5e1e9a804d5bc83`, drop-in
  `yakgrid-image-flux2-depth.service.d/71-span-placement.conf`, config
  `~/.local/share/yakgrid-process-node/yakgrid-image-flux2-depth-span.json`. Worker: `span-imagegen-b3677b0c-r2`
  (= 21cda1ba's `flux2.py`), config `~/yakgrid-image/depth/flux2-depth-worker-granted.json`.
- VideoX-Fun: the worker's `videox_fun_root` is now `~/yakgrid-image/VideoX-Fun-torchao-cpu`, a copy of
  `~/yakgrid-image/VideoX-Fun` that changes one call. Its locally patched `Flux2Transformer2DModel.from_pretrained` passes
  `device_map={"": "cpu"}` to `validate_environment`; diffusers then marks every weight as offloaded, and torchao
  quantizes none of them. The "INT8" transformer had been loading as 67.7 GiB of bf16, which is why this unit spilled
  to CPU and swap at all. The copy passes no device map for torchao. The original tree is unchanged.

Faults found on the way, and fixed in 21cda1ba:

- Cards filed under two hosts. yakgrid-llm reported host `xc-tower-ubuntu-gpu1`, and many process nodes report
  per-service hosts (`xc-tower-ubuntu-polytts-drama3-unconditioned`, `-sam21`, `-paddleocr-v6`, …) for cards whose
  device ids say `xc-tower-ubuntu/…`. Whichever node answered last filed the card, so FLUX's second card was "another
  host" and the planner (rightly) never split across it: "no device can fit even with preemption". The broker now
  files a disputed card under the machine its id names and logs `device … is claimed by two hosts`.
  The per-service host ids are still in those configs. They also split the tower's RAM into separate pools, so
  fixing them is worth doing when each node is next touched. yakgrid-llm is already fixed: drop-in
  `yakgrid-llm.service.d/zzzzzzzzz-host-is-the-machine.conf`, together with `hostId` in
  `/etc/yakgrid/pane-ask-runtime.json` (backup `*.before-machine-host-*`). That pane-ask runtime does not install
  either way: its `flash_next` unit is not served by that node.
- FLUX.2 refused `strategy: granted`. accelerate sized the INT8 weights at bf16, twice their real size
  (`stored_bytes`). The freshly initialised controller could not take its bf16 weights into INT8 tensors. And
  `stream_through`'s `Module.to` fails on torchao tensors.

Rollback: `~/span-b3677b0c/rollback.sh` removes the four span drop-ins and restarts. The yakgrid-llm drop-in and the
pane-ask `hostId` are separate; restore them from their backups.

### Same day, later: unguided FLUX.2 and a warm worker (adb796d1)

- FLUX.2 paints without a control image (blank control at scale 0, no depth evidence). The unit declares
  `unguided: true`, and the planner lets such a depth/inpaint specialist serve a request that pins its exact `model`.
  Deployed onto `span-imagegen-b3677b0c-r2` (`flux2.py`) and `span-fleetd-b3677b0c-hostclaim` (`planner.py`); the
  hostd release needs nothing, because there only `ocr` is specialist-only. The `"unguided": true` attribute was added
  to `yakgrid-image-flux2-depth-span.json` (backup `.before-unguided`).
- `idle_seconds: 600` in that config (backup `.before-keep-warm`). At 30 s the worker stopped between a picture and
  the next, and every picture paid the 6-minute load. This facade release predates `keep_warm_after_use_s`, so the
  floor itself is raised. The planner's evictions ignore it.
- Open: the critic LLM (`inkling_mini`, priority 110, an `exclusive_device` unit) still evicts an idle FLUX.2
  (priority 30) from card a46c4c2e. By design, priority does not shield a tenant from a whole-device claim; only
  `min_residency_s` does. But placements a peer reports carry no `loaded_at` (0), so that floor never protects a
  unit once its load has landed. histo works around it by painting a Short's pictures before critiquing them
  (3d57cc2e). A broker that stamped first-seen residency would let the floor work as intended.

## 2026-11-30: yakgrid-llm `thinking_off` (b59bc7d2) on the Inkling nodes

- zz-whitby and zz-leaky run `52345e0-…-saturated-selfview` plus local patches. The `engines.model_dialect` change was
  applied as a patch to a copy, `…-saturated-selfview-thinking`. It is started by the drop-in
  `yakgrid-llm.service.d/zzzzzzzz-thinking.conf`, and every Inkling-2-Mini unit in `/etc/yakgrid/llm-units.json` got
  `"thinking_off": {"reasoning_effort": "none"}` (backup `.before-thinking-off-20261130`).
- Same day, after that proved too weak on long prompts: `thinking_off` became request fields, and the Inkling units
  carry `{"chat_template_kwargs": {"reasoning_effort": "none"}, "thinking_budget_tokens": 1024}`. The patched
  `engines/__init__.py` in the `-thinking` copies was replaced with this version.
- zz-tower (`facade-fa0405ce-…-saturated-selfview-thinking`, drop-in `zzzzzzzzzz-thinking.conf`) got it on 2026-12-01
  without waiting for the repaint: requests the other nodes could not place were routed to its inkling, uncapped.
- 31adad91 is on all three: the unit loader had dropped `thinking_off`, so nothing was translated until then. Verified
  through whitby's YakGrid on the 10k-character story prompt: 1705 tokens and 58 s (12000 tokens, no answer, before).

## Deployed: dictation outage fixes (cf1b55df, dfd68ba0, 44109100, f1c12078), 2026-12-04

Incident: from 01:28Z the fleet broker on xc-tower-ubuntu (`livestack-fleetd`, :8801) could not
accept connections (`OSError: [Errno 24] Too many open files`): 338 `mesh-peer-loop` threads, one
epoll fd and one socketpair each, against a 1024-fd limit (`py-spy dump` showed every one parked in
`_LoopThread._run`). The cn speech router's only fleet view was that broker, so after its 300 s
stale window every dictation was refused (`no fleet view`). Before that, on 2026-12-03, about one
cn dictation in five ended `upstream_closed_after_commit`: the zz-tower0 facade acked audio while
admitting, then was refused a device (an exclusive training lease) and closed 1013, and the router
had already committed on the ack.

- fleetd: `span-fleetd-b3677b0c-hostclaim-peerclose` = the pinned release + cf1b55df (the broker
  closes the MeshPeers it drops). Drop-in `zzzzzzz-peer-close.conf`; roll back by deleting it.
- cn speech router: `deploy-router.sh f1c12078` (dfd68ba0: an ack is not admission, a refusal
  after acks re-places the session and replays its audio; f1c12078: a close after the final is a
  served session).
- polyasr facades on zz-tower0, zz-joe, zz-leaky, zz-whitby: `releases/main-061c9fdd-keepwarm-44109100`
  = main 061c9fdd's `process_node.py` + 44109100 (keep-warm adapts to the observed gaps between
  served sessions; still not a pin). zz-tower0 (was `4d15a23c331a22bd`) and zz-joe (was
  `fbac0514e0a36419`) ran November backports that advertised a cold or exclusively leased worker as
  warm, so placement sent every cn session to them first; the forward release reports
  `device_busy` and honest residency. A facade started with `30-mesh.conf` needs `mesh_outbound_py/`
  beside `process_node.py` (copied unchanged from the previous release), or it exits 3 at startup.
  Drop-ins `zzz-keepwarm-44109100.conf` (zz-tower0, zz-joe) and `zzzzzzzzzzzz-keepwarm-44109100.conf`
  (zz-leaky, zz-whitby); roll back by deleting the drop-in.
- Not moved: xc-tower-ubuntu polyasr :8767 (`49879c50`) and xc-mac-studio.

Follow-up the same day (b25bcc74, 0007916a):
- `fleet_rank.warm_for`: a node whose units all report `resident: false` is cold, and a classed
  speech node is warm for its own kind (`polyasr`) when one of its units is resident. Before, an
  unclassed cold facade counted as warm and a classed one was never warm, so cn dictation went to
  zz-joe in Canada ahead of the cn nodes, whose region distances were measured (zz-tower0 and
  xc-mac-studio hostd link probes: zz-leaky 10/32 ms, xc-mac-studio 9 ms) while zz-joe's was not.
- cn speech router: `YAKGRID_LLM_FLEET_URL=http://100.64.0.18:8801,http://100.64.0.21:8801`
  (env backup `env.bak.*.fleet-fallback`), deployed `deploy-router.sh 0007916a`. A lost source
  logs `router_fleet_source` with state `degraded` / `no_fleet_view`.
- xc-tower-ubuntu polyasr (:8766/:8767, one facade) and xc-mac-studio polyasr (:8765, plist
  backup `io.zigzag.polyasr.plist.bak-before-main-061c9fdd-keepwarm-44109100`) moved to
  `main-061c9fdd-keepwarm-44109100`, restarted while idle.
- Capacity-aware placement (325143e2, router c96f389d): facades publish device memory; a cold node
  whose device cannot hold the unit (free + idle lower-priority residents) is filtered with the
  numbers. Facades on zz-tower0, zz-joe, zz-leaky, zz-whitby and xc-tower-ubuntu moved to
  `main-061c9fdd-keepwarm-devmem-325143e2` while idle (xc-mac-studio publishes no CUDA memory, so it
  stays on the keep-warm release). fleetd's `-peerclose` release also carries eeb59ca6 (forwards
  `device_busy`), so an exclusively leased card is filtered rather than held as the cold fallback.

## Deployed: a grant made stale by a load or eviction is asked again (5cdbdeee), 2026-12-21

zz-leaky `polyasr` only. Release `~/.local/share/yakgrid-process-node/releases/main-5cdbdeee/process_node.py`
(main's file at 5cdbdeee, which is the previous `main-bf02a7ee` plus this change), selected by drop-in
`polyasr.service.d/zzzzzzzzzzzzzzz-stale-grant-5cdbdeee.conf`. Restarted with nothing in flight or resident.
Proof: a waited align (`X-YakGrid-Wait-S: 600`) from zz-tower0 returned 200 in 80 s, with qwen4_35b moved aside.
Other facades keep their releases. The change matters wherever one worker serves several units that evict each
other (polyasr's single executor). Roll back: delete the drop-in, daemon-reload, restart polyasr.

## Deployed: shared cards, proved capabilities, a reason per card, 2026-12-29

On zz-whitby, zz-dragon, zz-leaky, zz-joe and xc-tower-ubuntu. Release = `agent/share-idle-card-room-on-e7ae1dcc` at c11d88b0: the release leaky, whitby, dragon and
xc-tower ran (e7ae1dcc) plus 2b2859aa (gpu_run `--before/--after`) and this change, nothing else from main. zz-joe
ran 5896c833 + 6ab92fb6, so it also got what e7ae1dcc added (a busy unit yields to a more important request).
Replayed on zz-leaky: 4861 plans, 0 differences.

From zz-leaky, one host at a time (`H` = 127.0.0.1's own address or the ssh name):

    S=c11d88b0; R=.local/share/livestack-releases/hostd-main-e7ae1dcc-share-$S
    git -C ~/livestack archive $S node-py | ssh $H "mkdir -p $R && tar -x -C $R"
    ssh $H "printf '[Service]\nWorkingDirectory=/home/ubuntu/$R/node-py\nEnvironment=PYTHONPATH=/home/ubuntu/$R/node-py\n' \
      | sudo tee /etc/systemd/system/livestack-hostd.service.d/zzzzzzzzzzzz-share-$S.conf && sudo systemctl daemon-reload"
    ssh $H "python3 $R/node-py/examples/yakgrid-llm/safe_restart.py --broker http://127.0.0.1:8799 --wait-s 600"
    curl -s http://$H:8799/yakgrid/gpu/facts -H 'content-type: application/json' -d '{"paths":[]}'   # shares_cards: true

Interrupts: new admissions on that host wait while it drains and restarts. systemd also restarts polyasr, polytts and
the first-speaker service there, on zz-dragon yakgrid-llm too; the script waits until they are idle. A program under a
whole-card lease keeps running if the broker answers again before its lease lapses.

Undo: `sudo rm` that drop-in, `daemon-reload`, the same `safe_restart.py` line. Mixed releases are safe: a host on the
old one gives a `--share` job a whole card and is skipped by `--capability`.

zz-joe would not drain for over an hour: its polytts facade (release fbac0514) counted three finished requests as in flight. There was no
client connection, no new request and no CPU use, so polytts was restarted and the count went to 0. That facade ends a request only inside
its stream, which never runs when the caller leaves before the first byte. Main's facade already ends it in the response itself; zz-joe's
polytts still needs that release.

After all hosts: apply `histo-playback-share.patch` in each Histo worktree, and point `YAKGRID_NODE_PY` at the new
release's `node-py` (the `~/livestack` checkout is older). Only then undo zz-joe's Chromium diversion: the old script,
still in other worktrees, asks for `/usr/bin/chromium` and fails on two cards.

## Fault record with shared cards (`agent/faults-and-shared-cards` at 6c77db53), 2026-12-30

State at 09:50 UTC: on zz-tower2, zz-joe, xc-tower-ubuntu and zz-leaky. zz-whitby waits for a training to end.

Release = main 7629512c + shared cards and quiet runs + the fault record. It replaces `share-c11d88b0`.
**zz-tower0 stayed on 2608cb91** until 2027-01-01: its histo-reader launcher refuses any other broker. xc-mac-studio (5896c833) stays too.
Both are tested beside this release: never judged faulty for being old, and no obstacle to calling a third host down.

Order: zz-tower2 (observes only, no card), zz-joe (canary), zz-whitby, xc-tower-ubuntu, zz-leaky, zz-dragon.
From a machine that has the branch, one host at a time, `H` = its address in `/etc/livestack/fleet-brokers`:

    S=$(git -C ~/livestack rev-parse --short=8 agent/faults-and-shared-cards); R=.local/share/livestack-releases/hostd-main-7629512c-faults-$S
    git -C ~/livestack archive $S node-py | ssh $H "mkdir -p $R && tar -x -C $R"
    ssh $H "printf '[Service]\nWorkingDirectory=/home/ubuntu/$R/node-py\nEnvironment=PYTHONPATH=/home/ubuntu/$R/node-py\n$EXTRA' \
      | sudo tee /etc/systemd/system/livestack-hostd.service.d/zzzzzzzzzzzzz-faults.conf && sudo systemctl daemon-reload"
    ssh $H "python3 $R/node-py/examples/yakgrid-llm/safe_restart.py --broker http://127.0.0.1:8799 --check --wait-s 60"    # is anybody using it?
    ssh $H "python3 $R/node-py/examples/yakgrid-llm/safe_restart.py --broker http://127.0.0.1:8799 --wait-s 600"

`EXTRA`, set before the third line, is part of the release on these hosts and empty on the others:

- zz-whitby, zz-joe: `EXTRA='SupplementaryGroups=systemd-journal\n'`. hostd's user may not read the kernel log there, and a
  fatal Xid would be noticed after 45 s and not after 1 s.
- zz-dragon: `EXTRA='Environment=LIVESTACK_PROOF_PYTHON=/home/ubuntu/yakgrid/venv/bin/python\n'`. hostd's own Python has no torch.

On zz-leaky use this branch's `safe_restart.py` (`ssh $H python3 - --broker … < safe_restart.py`), not the one in 6c77db53.
That one refuses while CosyVoice (a sidecar of polytts that announces nothing) runs, and it does not read SenseNova's
`{"ok": true}` as healthy. A host whose card is leased whole is refused until the lease ends: its speech services answer 503.

Check: `curl -s http://$H:8799/yakgrid/faults` answers with `watch.running` true and `watch.kernel_log` "read".

Undo, per host: `sudo rm` that drop-in, `daemon-reload`, the same `safe_restart.py` line. The host is then on share-c11d88b0
again (zz-tower2: 2608cb91). `faults-<host>.json` may stay; older releases do not read it.

## Deployed: the GPU that is really in the host, with the fault record (`agent/faults-with-gpu-identity` at d97ecc67), 2026-12-30

On zz-leaky (no card) and zz-dragon only. Release = main 7dd3b823 + `agent/faults-and-shared-cards` up to 762d06e2. "Restart when
you are done" (25b5b1b1) is not in it; see the next section. The other hosts keep 6c77db53.

- hostd: release `hostd-main-7dd3b823-faults-d97ecc67`, same drop-in name as above, same `EXTRA` on zz-dragon.
- Every `process_node.py` service and yakgrid-llm: drop-in `z…z-gpu-identity.conf` (60 z), which changes only the path.
- On zz-leaky those services are installed but disabled, and its host hold stays, until a new card has passed a load test.

Checked: sam21 and klein started on zz-leaky and offered no card. On zz-dragon klein was started with the removed card's id and
uuid in both of its files; it logged the switch and made images on the present card. Not updated: `yakgrid-sensenova-0`.

Undo, per host: write the former path in the hostd drop-in, delete the `gpu-identity` drop-ins, `daemon-reload`, `safe_restart.py`.

## "Restart when you are done with this" (main at 53add56b), 2026-12-30

The owner approved it on 2026-12-30. zz-leaky runs `hostd-main-53add56b`: one request as a trial, then the move to this release by a
request of its own, each done in 2 s. zz-dragon runs it since
2026-12-31 07:35, moved with `safe_restart.py --quiet-s 3` (the evening before, 33 min of steady requests left no gap). A MiniMax H3
job ran on through the restart. No standing request has been tried there yet.
zz-joe, zz-tower2, xc-tower-ubuntu and zz-whitby followed the same day (18:46 to 18:49 EST on the 30th). A trial request ended
"done" on zz-joe (it first waited for a video job on one of the two cards), xc-tower-ubuntu and zz-whitby. zz-tower2 only observes
and answers 409 to such a request: restart it with `safe_restart.py`.
**zz-tower0 stays out** (2608cb91), xc-mac-studio too.

53add56b also lets the guard follow a socket to the service it starts. Without it every restart on a host with
`yakgrid-cosyvoice.socket` is refused ("unrecognized restart dependency").

Each host moved with the commands of the fault record section, the new `$S`, the same `EXTRA` and the same drop-in name. The former
drop-in is in `~/hostd-undo-53add56b/` on those four hosts.

For any later release: write the drop-in, `daemon-reload`, `restarts ask`. First on the canary, then on the others
without watching for gaps. `list` names what each host still waits for.

Facades keep their releases. A facade from before this one does not say whether it is ill when its card is out of service, so the
guard goes on refusing there until that facade is updated.

Undo: the former path in the drop-in, `daemon-reload`, `safe_restart.py`. `restart-requests.json` may stay; older releases do not read it.

## Restart when done, linked services closed in the hold (b68f0532), 2026-12-31

A restart of hostd also stops the services bound to it. The hold refused only model loads, so callers of a loaded model kept
coming and the restart had to hit a gap between two of them. Now the hold's drain names those services' ports and the language
facade answers new callers 429 `draining` with a retry time.

- hostd: `hostd-main-53add56b-archive-hold-b68f0532` = 53add56b with `drains.py`, `restarts.py` (b68f0532) and `ledger.py`
  (7d5f208b, the 90-day decision archive) and nothing else of main. zz-leaky and zz-tower2 run `hostd-main-53add56b-hold-b68f0532`,
  the same without `ledger.py`. zz-tower0 and xc-mac-studio stay out.
- yakgrid-llm needs the new `drains.py` only where it is bound to hostd: zz-dragon, and zz-leaky (disabled there). On zz-whitby and
  xc-tower-ubuntu it stays up through a restart of hostd.
- Installed on zz-dragon (without `ledger.py` at first), zz-leaky, zz-joe and zz-tower2. zz-whitby and xc-tower-ubuntu get it with the
  decision archive rollout of the same day; `systemctl show livestack-hostd -p WorkingDirectory` tells which one a host runs.
- Former drop-ins: `~/hostd-undo-hold-b68f0532/` on each host. Undo: put them back, `daemon-reload`, `safe_restart.py`.

Checked on zz-dragon with three overlapping embedding callers and no gap between requests: the request waited `PATIENCE_S` (600 s)
as designed, then callers got 429 for about 10 s and refused connections for 2 s, and the restart was done. **A test shorter than
10 minutes sees only the waiting phase** and looks as if the fix did nothing.

## zz-tower0 on the common release, with evict-from-the-holder (c59cf39f), 2027-01-01

The owner paused the histo training there and wants the 3090 used. hostd went from `hostd-main-2608cb91` to
`hostd-main-53add56b-archive-hold-b68f0532-evict-c59cf39f`: the release of the other hosts plus the eviction fix in
`hostbroker.py`, in one drop-in, `90-main-53add56b.conf`. What kept jobs away, in the order it showed:

1. 2608cb91 does not report `os`, paths or disk, so every job that names one was refused: "host does not report its os".
2. `fleet-reservations.json` (xc-setup) kept the card for `histo-reader`. Lifted while the training is paused. Put it back with
   `scripts/yakgrid-fleet-brokers-sync.sh` when it resumes.
3. hostd had no `LIVESTACK_NODE_CONTROL_TOKEN_FILE`. sam21 and paddleocr-vl refuse warm, evict and reclaim without it (401), and
   a drain of the whole card waits on them. It holds the `histo` key of that host's own `perception-principals.json`, mode 0600.
   **zz-joe and zz-dragon have no such file either.**
4. The guessed chipgen seed (8844, retired) blocked whole-card leases for 15 minutes after each restart. `LIVESTACK_PEERS` names the
   two real ones.
5. polyasr and its first-speaker service both offer `asr_first_speaker`. The drain evicted the one that did not hold it, every
   second, until the lease timed out. Fixed in c59cf39f. **zz-dragon has the same pair and needs this release.**

**Prove a host with a whole-card job while dictation is loaded**, not only with `--plan`: 3, 4 and 5 all pass a plan.
Checked that way: granted in 8 s, dictation answered afterwards (43 s cold). A score and an inpaint (Stable Audio 3) and a motion take
(Kimodo) ran there too.

The training launcher `harmony-gpu-3090-2608cb91-run.sh` checks the files of the old release and its record folder; the rename had
already broken both. `~/histo/scripts/yakgrid-gpu-3090-run.sh` takes the client from the running broker and needs no new pin.

Not for this host: MiniMax H3 (32 GiB RAM) and FLUX.2-dev depth on one card (54 GiB RAM). It has 30 GiB, two free slots, and its
board takes 128 GB.

Undo: `sudo rm` the drop-in, `daemon-reload`, `safe_restart.py`. 2608cb91 then applies again, with faults 1, 3, 4 and 5.

## What the YakGrid rename left behind on hosts, 2026-12-31

The host script stopped part way on zz-whitby, zz-joe and zz-leaky. Services were `active` and `/health` answered 200, but models
could not load: configs named folders that no longer existed. After any such move, check a real request per service, and:

- `GET /yakgrid/faults`: a service whose loads failed four times in a day is fenced and waits for a person. The refusal reads only
  "did not grant this device" (or "host memory unmeasured"). Repair the paths, then `POST /yakgrid/faults` with `action: return`.
- Environment files (`/etc/yakgrid/*.env`) as well as JSON configs: zz-joe's embedding settings were in one.
- `examples/harmony-llm` inside a hostd release: hostd looks for `examples/yakgrid-llm/safe_restart.py`, and without it
  `restarts ask` is refused with "its release has no guard".
- A hostd that has not been restarted answers only `/harmony/…`, and callers with new names get 404.
- Declared launch recipes keep old paths. Declare them again from the live files (`unit_catalog --import`, `--import-llm-units`),
  or regenerated files bring the old paths back. Backups: `~/.cache/livestack/unit-catalog-<host>.json.pre-yakgrid-recipes-20261231`.

**xc-mac-studio** moved on 2026-12-31 at 10:04 EST, in 7 s: hostd, polytts, both polyasr nodes and the embedding node together,
because a broker answers only one of `/harmony/` and `/yakgrid/`. Same releases, renamed in copies ending in `-yakgrid`
(`hostd-main-5896c833-yakgrid`, `main-…-yakgrid`, `gemma-metal-0cfcd631-yakgrid`). `~/polyasr/harmony_units.py` keeps its name until
that checkout is updated; the node configs name it. Undo: the plists and node files in `~/.local/share/yakgrid-mac-switch/before/`.
