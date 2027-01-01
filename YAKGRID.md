# YakGrid — GPU-residency arbitration for the fleet

**YakGrid** is Livestack's priority-preemptive, lease-based GPU-residency layer. It
lets independent model servers — live ASR/TTS, interactive chip generation, batch
meeting-digest — **share one host's GPU (or a mesh of GPUs) by priority instead of
fighting over VRAM**. One model, resident once, serves unlimited concurrent leases;
when demand exceeds capacity, the least-important idle work yields to the most
important.

YakGrid does not have its own repository — it lives inside `livestack`:

| Piece | Path | Role |
|---|---|---|
| **Residency core** | `shared/src/residency.rs` | Pure Rust per-process resident-set state machine + functional-health evict/reload. State-in/plan-out. |
| **Python binding** | `shared-py/` (`shared_py`) | pyo3 wrapper exposing the Rust core to Python. |
| **Executor shim** | `node-py/livestack_node/` (`manager.py`, `coordinator.py`, `freeing.py`) | Thin per-process side-effects shim (load/unload/probe/gc) over the Rust core — `ModelManager` + `ResidencyPolicy` in `manager.py`. The `ModelManager`/`Coordinator` seam each server implements. (Retired `polycore/`.) |
| **Node kit** | `node-py/livestack_node/` | The lease-driven `Coordinator`, the `/livestack` REST facade, the `attach()` one-liner, and the live device meters. |
| **Placement planner** | `node-py/livestack_node/planner.py` | The pure cross-process **brain**: `WorldState → Plan` (load/evict/grant/defer). |
| **Broker daemon** | `node-py/livestack_node/hostd.py` + `hostbroker.py` | The **authority** that runs the planner across processes on a host and dispatches actions. `python -m livestack_node.hostd`. |
| **Membership** | `node-py/livestack_node/membership.py` + `announce.py` | Who is on this host, and who has gone. Pure roster/state machine + the node-side registrar. |
| **LLM unit server** | `node-py/examples/yakgrid-llm/` | A worked `ModelManager`/`Coordinator` implementation: one vLLM subprocess per declared unit, plus the OpenAI-compatible proxy that resolves a stated REQUIREMENT to a unit. This is where the request language (`yakgrid_requires` / `model: "require:..."`) lives. **It is the reference server, not a toy** — node-a runs it. |

`livestack_node/` also carries fleet modules beyond this doc's scope — `client.py`,
`fleet_dispatch.py`, `fleet_scheduler.py`, `provision.py`, `provision_runpod.py`,
`measure.py` (tests `test_fleet_*.py`, `test_provision.py`).

## Exclusive-device leases

`Unit.exclusive_device` controls co-residency; a broker-owned **device lease** coordinates an actual drain for one caller. `POST /admit` with `exclusive_device: true`, `selector.device_id`, and `min_free_bytes` persists a drain before evicting idle managed tenants, reclaims allocators, and requires a fresh memory reading above the requested threshold before issuing a lease. Busy, hard-pinned, young, in-flight, unavailable-peer, and external-memory conditions are blockers rather than invitations to OOM.

The SQLite record in `device_leases.py` survives broker restart. It does not survive a reboot: timestamps come from `time.monotonic`, which restarts near 0, so each lease records the kernel boot id and the store releases (`reason = previous_boot`) every active lease from another boot when it opens. Heartbeat expiry enters `expired_draining`, not immediately shared scheduling. Ordinary admissions and warm/restore work stay fenced until valid release or cleanup; only the matching `device_lease_id` admits the owner afterward. `client.exclusive_lease()` handles renewal and release without accepting degraded grants.

A multi-GPU worker holds one primary placement and several same-owner device leases. Its gateway supplies ordered `device_lease_ids`; the broker validates every lease and uses the first for placement. `LIVESTACK_DEVICE_METERS` supplies measured memory for local CUDA devices that have no model facade. The worker returns every device/lease pair, and the gateway rejects missing or mismatched evidence.

### One arrival order per device (2026-11-03)

`wait_s` on `POST /admit` holds a request in a queue — plain admissions in hostd's per-requirement `AdmitQueue`, exclusive acquisitions FIFO per device. Until 2026-11-03 those were two separate lines that never compared arrival times, and the gap starved a waiting request of another kind:

- **Observed** (node-a, 2026-11-03 03:26–05:10 CST): a drama3 TTS request (19.3 GB, one 24 GB card) waited while back-to-back FLUX depth jobs (exclusive leases on both cards) ran. Each time a FLUX lease ended, the waiting TTS admission did preempt the idle FLUX unit and warm drama3 — but the *next* FLUX job, which arrived after the TTS request, began its exclusive acquisition during that warm, waited on the `in_flight` blocker, and drained drama3 1–3 s after the load landed. The process-node facade then found its granted unit gone and answered `503 YakGrid grant did not warm this provider`. Every retry for 1.5 h ended the same way; `last_evicted_at` showed drama3 evicted within seconds of each warm.
- **Rule now:** the broker records when every held waiter arrived. The head of a device's exclusive line does not begin while an **older** held admission whose kind a peer on that device declares is still waiting; a held admission does not plan while every device that can serve it has an **older** exclusive waiter. So whoever waited longest goes first, whatever its kind.
- **No lock-out by a hopeless waiter.** An older admission that has been planned since the device came free and was still not granted (lower priority than a resident, does not fit) is not waiting for this device, and stops holding the exclusive line back.
- **A grant is usable.** A unit granted to a requested admission is not drained by an exclusive acquisition for `grant_hold_s` (30 s; blocker `granted`), so the caller can start the work it waited for; once it runs, it is `busy` and the facade refuses eviction.
- The facade's "grant did not warm this provider" therefore means a genuine failure, not a lost race. A TTS caller that needs several calls (capabilities, then the job) may still wait behind a FLUX job that arrived between its calls — that is the queue working, and its wait is bounded by its own `yakgrid_wait_s`.

### Busy means a request is in flight (2026-11-03)

A process-node facade reports every unit of its worker `busy` while it holds an admitted request (one process: any request protects it from stop/evict), and the broker treats a busy unit as an exclusive-drain blocker.

- **Observed** (node-a, 2026-11-03 ~01:39–02:15 tower time): `GET /status` showed `mesh://livestack/tower-asr-1` with asr/align/diarize all `busy: true` while the polyasr worker said every unit idle (`active_requests: 0`, 256 MiB on the card), and the facade's own `load.in_flight` was 1. Every exclusive admission of `4bac2869` timed out on blocker `{"kind":"asr","type":"busy"}`, so the image gateway answered 503 and the histo history-scroll pipeline could not paint.
- **Cause:** the in-flight count leaked one. `finish()` awaited `self.lock` from the proxy response's `finally`; when an HTTP client went away (Starlette cancels the streaming task on `http.disconnect`) while the 2 s sweep held that lock polling the worker, the cancelled `finally` never reached the decrement. Nothing ever returned it.
- **Rule now:** a hold is a token owned by the request's task. `finish(token)` is synchronous and runs first in cleanup, so cancellation cannot skip it, and a hold whose owning task has ended is released when `busy` is computed (logged as a warning), so missed cleanup cannot block a device past the request that took it. Regression tests: `node-py/tests/test_process_node.py` (`client_gone_mid_response…`, `a_hold_never_outlives…`).

### A busy tenant waits within the caller's window (2026-11-03)

`wait_s` (the caller's `yakgrid_wait_s`) is the whole time the caller can wait; `wait_timeout_s` (profile default 240 s) is not a second, shorter budget for the same wait.

- **Observed** (node-a, 2026-11-03): histo inpainting requests with `yakgrid_wait_s: 3600` were answered `503 exclusive admission refused: timeout` after 240 s, every ~5 min (the client retries), with blocker `[{"kind":"asr","type":"busy"}]` on `4bac2869`. The queue phase honoured the window, but once at the head the drain was bounded by `wait_timeout_s` alone. The paired `a46c4c2e` lease was released within milliseconds of each timeout, but sat drained and idle for the 240 s of every failed attempt.
- **Rule now:** a drain blocked only by blockers that clear on their own — `busy` (a tenant finishing its work), `in_flight`, `granted`, `residency_floor` (`SELF_CLEARING_BLOCKERS` in `hostbroker.py`) — rolls its deadline forward, up to the caller's window (arrival + `wait_s`). `wait_timeout_s` now bounds a **stuck** drain: `peer_unavailable`, `memory_unknown`, `external_memory` end the attempt `wait_timeout_s` after the drain last stopped being merely busy. A deadline is never shorter than before, and `wait_s: 0` keeps the old bound exactly.
- **Cost, by design:** while the drain waits, the device is fenced (draining) and a multi-device caller (the FLUX gateway leases its devices in order) holds the devices it already has. That is the arrival order working: the caller asked first and said how long it could wait. A tenant that reports `busy` when it is idle is a reporting bug, not this policy's to work around — and under this rule it costs the caller its whole window rather than 240 s, so it matters that `busy` is true ("Busy means a request is in flight" above; the asr `busy` in this incident was that leak).

### A lease holder's work never waits for its own waiters; a gone caller holds nothing (2026-11-03)

- **Observed** (node-a, 2026-11-03, tower time): histo's history-scroll chain was killed mid-request when its pipeline restarted. Its FLUX inpaint request B stayed in the gateway's line, and the chain's retry Y queued behind it on `a46c4c2e` from 12:00:30. At 12:22:04 B took both cards' leases (ledger rows 214 `a46c4c2e` and 215 `4bac2869`, both with B's request ids). B's own drain then evicted the FLUX unit, so its facade had to admit it again, with B's `device_lease_ids` and `wait_s: 3600`. Under the arrival order above, that admission yielded to Y, the older exclusive waiter on `a46c4c2e`, and Y was waiting for B's lease to end. Nothing ran for 37 min, until Y was refused at 12:58:57 (`waited 3507s of 3506.94s; device still held by request image-gateway-b419f5cb… (exclusive)`). B's load went through a second later, and the worker then spent 22 min generating an image nobody would receive. Both of B's rows were released at 13:21:47. Row 215 was not leaked: it was B's second lease, held and heartbeated by a live gateway thread.
- **Rule: lease-bearing admissions take no part in the arrival order.** An admission that carries a valid `device_lease_id(s)` is the work its lease was taken for, and every waiter on that device is waiting for it. hostd neither registers it as a held waiter nor makes it yield (`hostd.py`, `holding = None`). Test: `test_exclusive_http.py::test_http_lease_holders_own_admission_never_yields_to_exclusive_waiters`.
- **Rule: one global acquisition order.** A multi-device request keeps the devices it holds while it waits for the next ("A busy tenant waits…" above). That is deadlock-free only if every request takes its devices in the same order, so the gateway acquires in sorted device-id order, whatever order the profile lists. The profile order still decides the evidence and the primary placement (`gateway._device_leases`). Today every profile starts with `a46c4c2e`, so this is insurance against a future profile, not the cause of this incident.
- **Rule: a caller that hangs up stops everything it started.** hostd checks about once a second whether the caller of a waiting `POST /admit` has disconnected (`caller_gone`). A queued exclusive waiter gives up its place, a drain it began fails with `reason = caller_gone`, a lease granted as it left is released, and a held plain admission stops waiting. The image gateway watches its own client the same way. When the client hangs up, it cuts its outbound dials (`transport.Cancel`: the socket is shut down, so hostd and the facade see the hang-up), skips the worker call if it has not started, and releases every lease it holds. The worker's facade sees a cut generation as a client gone mid-response and drops its hold ("Busy means a request is in flight" above), so the next drain can evict a worker still computing. Tests: `test_exclusive_caller_gone.py` and `test_imagegen_gateway_hangup.py`, against real uvicorn servers, plus the refused-second-device and failed-worker release paths.
- **Remaining gap:** if a caller leaves in the instant between hostd granting a lease and the response being written, the lease has no heartbeater and lapses at its TTL. The FLUX profile's TTL is 1800 s.
- **Restarting hostd takes up to 90 s** while long-polls are open: uvicorn waits for them, then systemd SIGKILLs hostd. Those waiters are answered 503 and their callers retry. Held leases survive the restart (SQLite), but a heartbeat that lands in the gap stops that holder's heartbeat thread. The lease then lapses at its TTL, unless the holder releases it first, which it does when its work ends.

### Four 503s in one morning (2026-11-04)

The history-scroll chain's FLUX requests on node-a failed four ways in a row. Each had its own cause.

- **`exclusive admission refused: timeout` after an hour, both GPUs idle (07:00–07:59, tower time).** The drama3 TTS worker counts a job as in flight (`busy`) from the moment it accepts it, then asks hostd to run it, retrying every 30 s. A FLUX drain of `a46c4c2e` waited on that `busy` (a self-clearing blocker, so it waits up to the caller's window) while fencing the card against drama3's admission. drama3's job was refused 118 times; it was granted at 08:00, one second after the FLUX window ran out. **Rule:** a *draining* device does not fence the admission of a unit that is already resident there and busy. That unit is what the drain is waiting for, and letting its job run is how the wait ends. Everyone else stays fenced, and an `exclusive` lease is never opened (`HostBroker.snapshot`). Test: `test_exclusive_http.py::test_http_a_busy_tenants_own_admission_passes_the_drain_waiting_for_it`.
- **`heartbeat failed: timed out` (09:59:19).** hostd stalled for about 6 s at 09:57:36, and one lease heartbeat timed out (5 s). The client's heartbeat thread gave up on that single miss. The 30 min job then finished with its 1800 s leases intact, and its caller was still answered 503. **Rule:** a heartbeat that does not arrive is retried until the next try could land after the lease's TTL; only an explicit rejection (`ok: false`) ends the lease at once (`client.exclusive_lease`, e88dfae0).
- **`exclusive admission refused: previous_boot` (10:27:21), and a lease `released` under its own drain (10:28:43).** Nobody deployed anything. Agents were running livestack's test suite on the tower, from worktrees of main. Seven test files built the hostd app without `LIVESTACK_LEDGER_DIR`, so they opened the LIVE `~/.cache/livestack/device-exclusivity.sqlite3`. main's boot-id store then released every active lease as `previous_boot`, because the deployed hostd predated boot ids and stamped `''`. A test broker's reconcile can also drive the live rows, and that is the likely source of the reason-less release. The same runs killed the next job's leases at 10:31. **Rule:** `tests/conftest.py` points `LIVESTACK_LEDGER_DIR` at a throwaway dir for the session (395b40f1), and the tower's hostd now stamps real boot ids, so a same-boot open is harmless. A test run on a production host must never share that host's state; set the ledger env vars when running from an older worktree.

### A cut request stops its GPU work before its leases go (2026-11-07)

- **Observed** (node-a, 2026-11-07): two FLUX.2 inpaint requests were cut mid-job (a gateway restart at 06:43, a probe whose client gave up after 600 s at 08:47). The image gateway released both device leases at once (the hang-up path of 97173b45), but the FLUX.2 facade kept waiting on its worker, so the worker never saw its caller go and generated 12-15 min more on both cards with no lease. The facade reports its unit on its primary device only, so the second card's ~16 GB looked like `external_memory` to the next request's drain, which timed out at 240 s (a stuck-drain blocker, see above), three times running.
- **Rule now**, at each hop:
  - the **gateway** keeps the device leases after a cut or failed worker call until the worker's facade reports every unit idle (`_await_worker_idle`, bounded by `request_timeout_s`; a facade that stops answering for 30 s counts as gone, and one whose `worker.running` is false counts as idle whatever its units say: an older facade kept a stale `last_error`, so `busy: true`, after its worker exited, and held a cut's leases 17 min until it was restarted, 2026-11-07 09:45-10:02);
  - the **process-node facade** cuts its call to the worker when its own caller hangs up before the answer;
  - the **image worker** sets a cancel when its caller disconnects, and the runtimes pass `runtime.stop_when` as `callback_on_step_end`, so the pipeline stops at the next denoising step (12-15 s for FLUX.2 there) with `GenerationCancelled`.
- So a cut job frees the cards within about one step, and until it has, the leases say the cards are taken.

This is exclusivity over **participating managed tenants and valid leaseholders**, not a license to kill unmanaged GPU processes. Direct warm/ensure calls outside admission are outside that contract. External memory is measured and can block acquisition. Production activation of an exclusive drain is a separate operational action.

### Speech behind an image job: say so, do not hide it (2026-11-04)

Measured on node-a (journal, 24 h): 496 `speech session refused: YakGrid did not grant this device` against 12 ASR loads. The cause is the exclusive lease above: the image gateway leases BOTH GPUs for one FLUX job (about 15-30 min each, back to back; `~/.cache/livestack/device-exclusivity.sqlite3`), and a lease is an active job, so the planner never evicts for speech. Until now the facade hid all of this: `/health` stayed 200, the roster said `ready: true`, the refusal carried no reason, and clients (hub ranking, app picker) kept choosing the node and burned ~45 s of retries (`failover_exhausted` in `asr_outcomes`) before reaching a free provider.

- **Facade (`process_node.py`)**: while the node's device holds an active exclusive lease and its worker is not resident, `/livestack/capability` reports `ready: false` with `detail: "device held exclusively by <owner>"` and `/health` answers 503 `device_busy`, so probers rank it down. The check is a read-only `GET /fleet` (3 s cache); an unreachable broker is "unknown", never "busy". A refused admission now carries the planner's `defer_reason` in the 503 detail and the journal, plus `Retry-After: 30`.
- **`admit_wait_s`** (node config, default 0): hold an admission at the broker for room instead of refusing on the first pass (a residency floor of 60 s after a model load is the other common refusal). Waiters queue per the arrival-order rule above. Leave it small for speech: a lease can outlast any sensible wait; fail over rather than wait out a FLUX job.
- **Speech behind a chat model's serve grace** (2026-12-20): an admission that states no wait budget never overrides the grace (`_protection`), so a card serving an LLM steadily refused every dictation. Set `admit_wait_s` on that speech node to at least the LLM's measured reload (`load_s` in the broker's `/yakgrid/ledger`): an idle LLM is then evicted for speech, a busy one is waited for that long.
- **Cold speech nodes** are ranked by distance band, then free room before "must evict", then load. A nearer band still wins.
- **Pricing the wait, in shadow** (`placement_cost.py`, `YAKGRID_PLACEMENT_SHADOW={"polyasr": "waiting-cost@1"}`): logs beside each decision which target would cost people the least waiting. It never acts. Nodes publish `load.cold_start_s` for it; a node that does not is left unpriced.
- **Speech does not cross an ocean to save a short load**: when every warm speech node is measured 200 ms or more away, a cold one under 200 ms with measured free room goes first and the warm ones stay as the fallback. Speech only; for other kinds warm still beats cold.
- **A more important unit can be moved, never dropped, for a less important one**: if it is idle and another card its broker manages has free room, the planner relocates it (`_victims_with_a_move`). One host only: each host broker plans its own cards, so nothing moves between machines, and the moved unit is unloaded before it is loaded again.
- **A broker whose admissions take ~0.5 s each** is usually pruning an overgrown snapshot store under its plan lock (releases before c99459d8): every waiting admission on the host queues behind it, and its links look hundreds of ms long to its neighbours.
- **Not changed, by design**: speech does not evict a unit with an active job. Capacity for dictation while FLUX runs needs a placement that leaves a GPU (or ~8 GB plus headroom) outside image leases, or an ASR provider on another host; that is a fleet decision, not a planner one.

## Holding a device for a human

An exclusive lease is held by a live process. To reserve a card for work YakGrid should simply stay off (a multi-day training run), **hold** it: the planner drops the device from its world, so it is never a placement, eviction or warm target. No need to stop hostd or the model servers.

- Standing (survives restart): `LIVESTACK_DEVICES='{"node-d/gpu0": {"hold": "histo training"}}'`.
- Runtime (memory only): `POST /devices/<id>/hold` with `{"reason": "histo training"}`; `{"reason": null}` releases it.

The device id is the one the peers report (`GET /status`). A hold does not stop unmanaged processes, and it does not evict what is already resident: drain first (or hold before the peers load).

A hold is a reservation, not a fault. For something broken, or a machine in repair, use the next section.

## Broken cards, hosts and services (2026-12-30)

Each broker keeps one record of what is broken: `device:<id>`, `service:<card>/<model>`, `host:<id>`. Placement,
leases, `gpu_run` plans, node readiness and the page read that record, so nobody has to choose another card by hand.

    python -m livestack_node.faults list
    python -m livestack_node.faults recheck [<part>]            # measure again now: after cleaning a disk, restarting a service
    python -m livestack_node.faults repair host:zz-dragon --by <who> --why "replacing the driver"
    python -m livestack_node.faults reboot host:zz-dragon --by <who> --why "new kernel" --back-in-minutes 15
    python -m livestack_node.faults return host:zz-dragon --by <who> --why "driver 595 is in"
    python -m livestack_node.faults retire device:<id> --by <who> --why "given up on"
    python -m livestack_node.faults report device:<id> --by <who> --why "wrong product; right on another card"
    python -m livestack_node.faults work   device:<id>          # what it did in the last 48 hours
    python -m livestack_node.faults prove  device:<id> --by <who> --minutes 10
    python -m livestack_node.faults note   device:<id> --by <who> --why "10 min product test passed on driver 595"   # history only

`--broker` names another broker, for a host that is down: what a person says reaches every broker, and the newest word
wins. `report`, `work` and `prove` go to the card's own host.

**Before you repair or reboot a machine, claim it** (`repair`, `reboot`). The second claimant is refused with the first
one's name and reason. A host that is down before its stated return is shown as planned; after that it is a fault.

| Fault | Noticed by | Within about | Taken out | Returns when | How fast, once that is so |
|---|---|---|---|---|---|
| Fatal Xid | kernel log | 1 s (45 s through `nvidia-smi` where hostd may not read the log) | that card | a person: `prove`, then `return` | 15 s after `return` |
| Card gone, or driver asks for a reset | `nvidia-smi` | 1 min | that card | the same | the same |
| Wrong result | `report`, `prove` | when it is reported | that card | the same | the same |
| Driver hangs or fails | `nvidia-smi`, 10 s limit | 1 min | that card, or all cards when it names none | the driver answers for 60 s, and a small known-answer product is right | about 70 s |
| Driver replaced under running programs | `nvidia-smi` | 1 min | new loads and jobs on the card | the new driver is loaded (a reboot), and the small product is right | about 20 s |
| Card not read for 90 s | the watch itself | 90 s | that card | it is read | about 10 s |
| Host unreachable | links, and a second broker that agrees | 3 min | the host | it answers for 30 s | about 40 s |
| Broker down or hung | links | 2 min | calls to that broker | it answers for 10 s, or 30 s if it hung | about 20 s or 40 s |
| Disk full | free space under 1 GiB | 45 s | new loads and jobs on the host | 5 GiB are free, read twice | 5 s with `recheck`, 10 s without |
| Disk that cannot be written | 4 KB write | 1 min | the same | it is written for 15 s | about 20 s |
| Memory gone and stalled | `/proc` | 3 min | the same | 6% available, or programs hardly waiting for it, for 30 s | about 35 s |
| Model that fails to load | three failed loads in a row | the third | that model on that card, unless it is the only one | its service was restarted, or 30 min passed | about 10 s |
| Card on which good jobs fail | two jobs in a row that worked elsewhere | the second | that card | 30 min passed, and the small product is right | about 20 s |

- **One bad reading takes nothing out.** The part is `suspect` and still works. Each fence within a day doubles the time
  it is watched; the fourth waits for a person. Free space and the loaded driver are exact measurements, so neither
  rule applies to them: the gap between the two disk marks stops the going in and out.
- **A fault is a statement about now.** What is out is read every 5 s. If nothing has read it for a minute (90 s for
  links) it is `unknown`: still out, and being read again. Only what a person retired, or must prove, stays without reading.
- **Say so after a repair.** `recheck`, or `POST /yakgrid/faults/recheck` with `{"part": ...}` or nothing, measures at once
  and answers with the new state, or with what is missing ("needs 4.5 GiB more free"). It cannot declare anything
  healthy, so any program may call it; calls within 2 s share one measurement. `return` and a broker's start do the same.
- **Everybody learns at once.** A broker whose record changes tells the others to read it again, and plans again itself.
  `gpu_run` waits on that change. A lost message costs one round (5 to 15 s).
- **Waiting jobs move.** A request waiting for the card is refused at once with the reason, and `gpu_run` plans again.
- **Running programs are not stopped.** When the program ends, `exclusive_run` says `device-lost` and exits 76. `gpu_run` runs it again on
  another card only with `--repeatable`. After a lost connection (255) it never does: the program may still be running.
- **Shared cards and quiet runs.** A program sharing a card is told of a fault like any other. `gpu_run --quiet` runs it
  again on another card without asking, since a quiet run may be repeated anyway. A failure beside other work is not
  counted against the card.
- **A broker on an older release** cannot see faults or claims. It is never judged faulty for that and gives no evidence
  about others. Upgraded brokers write a claim on its host into their own plans; plans made at the old broker, and work
  it starts itself, do not see the claim.
- **Not everything at once.** At most a third of the fleet's cards (or hosts), and at least two, are taken out
  automatically. Past that the part stays in, marked as held back. Alerts go to `LIVESTACK_FAULT_NOTIFY_CMD` (one JSON
  document on stdin).
- **A broker that lost its own network accuses nobody.** It must reach more than half of the other hosts, one of them
  must agree, and none may disagree.
- **A bad job does not take cards out.** A program that has worked nowhere counts against no card.

`prove` multiplies matrices with a known answer at full load. zz-dragon's card passed a short check and then gave a wrong
answer after a minute, so it runs 5 minutes or more. It can crash a bad card and its host, which is why it runs only when
asked, on a card that is out of service and not leased. Silent errors on a card in service are not looked for: a
consumer card has no memory error counters, and only sustained load finds them. A job that can check its own answer
should `report`.

hostd's user must be able to read the kernel log (group `systemd-journal`); `GET /yakgrid/faults` says under `watch`
whether it can. The proof needs torch in hostd's Python, or `LIVESTACK_PROOF_PYTHON`. The record is
`faults-<host>.json` in the ledger directory. `LIVESTACK_FAULT_DISK_GIB` (1) and `LIVESTACK_FAULT_DISK_BACK_GIB` (5 times
that) are the two disk marks. The workload authority's `host-hold` is separate: it stops workload jobs,
and a person retiring a whole host sets both.

## Two brains, two layers

- **`planner.py` — placement** (cross-process): given the whole world (every unit's
  footprint, priority, residency tier; what's resident/busy; measured free memory),
  decide *what should be resident where*. Pure function, fully unit-tested, no I/O.
- **`residency.rs` / `livestack_node` — execution** (per-process): inside one server,
  own the resident set, the idle clock, and functional-health reload. Carries out
  warm/evict on the GPU thread.

The broker is the thin layer that turns one into the other across the separate
`polyasr` / `polytts` / `chipgen` processes (an in-process coordinator can only move
its own units).

## Membership: starting a node is the only action required

A node **reports for duty**. On startup, and every 30 s after, `attach()` POSTs
its facade URL to the broker (`LIVESTACK_BROKER_URL`, default
`http://127.0.0.1:8799`) and the broker snapshots it from there. There is
nothing to configure: the node knows the port it is about to serve, and it
retries until the broker answers, so start order does not matter and a broker
restart refills from the nodes within one interval.

`LIVESTACK_PEERS` still works, demoted to **seeds** for nodes too old to
announce themselves, and the localhost defaults (`8766/8100/8844`) stay as
seeds too. They are guesses — this fleet's polyasr serves 8765, not 8766 — but
a wrong guess is now *visible* (`mia` in `GET /peers`, with its connect error)
and *cheap* (probed on a backoff, not every cycle), which is exactly what it
was not before. Removing them would silently empty the roster of every existing
deployment on upgrade, until its nodes were upgraded too.

The broker ages each peer from its last **success** — `fresh` → `suspect` (45 s)
→ `mia` (10 min) — and probes absent peers on a backoff instead of every cycle.
Any single success restores `fresh` immediately: membership is a report, not a
promise. Transitions are logged; "still gone" is not an event. Before this, a
node that was down produced one identical log line per reconcile tick — 92,089
of them and 9.2 MB on one host — with no way to tell three weeks of absence from
three seconds.

The observe-only fleet broker reads up to six independent residence endpoints
at a time. It records health as each response arrives, then builds the plan
in canonical peer order. Overlapping fleet snapshots share that limit. Known
aliases and peers in backoff do not consume a slot. Only a successful read
from the same registration establishes life. Host brokers that dispatch work
keep sequential reads.

The observe-only fleet view shares a separate window of six capability
reads between callers. Current peers with measured residence respond first
when many descriptors expire together. A concurrent reader sees completed
observations within the cache lifetime. A fresh, measured peer with an
explicitly ready descriptor can renew during the last third of its lifetime,
up to five seconds early. That does not move the original deadline. A failure
immediately invalidates the old observation. An expired descriptor without a
replacement reports `capability_pending` and a failed read reports
`capability_failed`. Neither can confer readiness.

A **registered** peer is pruned after a bounded absence (it will re-announce);
a **seeded** peer never is, because an operator writing it down said it ought to
exist. `GET /peers` reports state, how long each has been unseen, and the last
probe error.

`GET /livestack/capability` is the node's **readiness descriptor** — the stable
thing a consumer reads instead of scraping `/health`. `ready` means the model is
resident and the server's own functional probe passes; a probe that throws
reports not-ready rather than falling back to a generic claim of fitness.

Design record: `_plans/peer-membership.md`.

### One process, reached twice, is one node

A broker routinely holds the same server under two URLs: the localhost seed it
starts with (`http://127.0.0.1:8766/livestack`) and the address the node
announced (`http://100.64.215.1:8766/livestack`). It counted them as two. On
node-a that made one polytts into two resident `voxcpm` and two polyasr
into three `asr` — about 35 GB of declared units modelled on a 24 GB card, in
the broker that decides what to evict. Every host that seeds localhost and also
runs announcing nodes had it, and nothing said so until the map drew the card.

`node_id` (`hostname:port`, from `attach()`) is the node saying WHICH PROCESS it
is — `host_id` is a name it picks, `device_id` is the card it shares, and
neither answers that. A peer whose `node_id` was already seen this snapshot is
**aliased**, not pruned: it keeps its row with `alias_of`, because a seed is an
operator saying this ought to exist and an absence must stay a row. The peer the
NODE announced wins over the one an operator guessed. A node too old to report a
`node_id` opts out — a broker must not invent an identity and drop a real node
over a guess.

**The alias is settled before the probe, not after it.** Reading `node_id` off
the answer means no answer, no de-duplication — and a node's facade blocks
while it serves, so a failed probe is what a BUSY node looks like, not a rare
one. When one of the two addresses failed, the unreachable branch added that
address's remembered placements and skipped the check while the live address
added the same node's real ones. Measured on node-a 2026-09-18:
`llm_small` and `ocr_ovis2` each counted twice on one 24 GB card, the planner
could not fit a 15.3 GB model beside the phantoms, and every request for it
came back `could not place it on any device`. Node ids already learned settle
the alias before any probe in the cycle.

**Sticky residency belongs to the node that reported it.** The memory that
stops a busy node's blink from looking like an eviction is keyed per peer. It
was keyed by `(kind, device)` across the whole broker, with "does this peer
serve it" tested by unit NAME — so on a host whose two LLM nodes read one
units file, both DECLARE `llm_small` while one holds it, and the node holding
nothing re-asserted the other node's copy on the other node's card, every
cycle.

## Residency tiers & priority

Residency tier (per unit, mirrors `livestack_node.manager.ResidencyPolicy`):

- **HARD_PIN** — kept warm, never preempted, never the last replica evicted (ASR).
  A tier is per NODE, and residency is per PROCESS: a second polyasr sharing one
  card holds its own copy of the weights, so two HARD_PINs are two floors neither
  of which may ever be preempted. The primary keeps the floor; a replica sets
  `POLYASR_ASR_RESIDENCY=unpinned` (or `soft_pin`) and earns its residence.
- **SOFT_PIN** — preferred-warm but preemptible under pressure; restored with
  hysteresis once pressure settles (TTS / voxcpm).
- **UNPINNED** — pure demand residence; first evicted, last restored (chipgen).

Priority is **decoupled** from the tier (lower = more important). Default fleet
priorities (`hostd.DEFAULT_PRIORITIES`):

```
asr 10  <  align/diarize 15  <  qwen/voxcpm 20  <  chipgen 30
```

So a meeting-digest `align` (demand-driven, UNPINNED residence, but priority 15) can
preempt idle TTS or chipgen.

Two anti-pathology guards: **anti-thrash** (a freshly-loaded unit is protected by
`min_residency_s` before it may be preempted; a preempted SOFT_PIN waits
`restore_debounce_s` before restore) and **anti-starvation** (a deferred request's
effective priority ages upward so low-priority work is never starved forever).

**A load serves before it can be evicted (2026-12-02).** Whatever the priority, a
resident unit is protected (planner `_protected`):

- for its `min_residency_s`;
- until it has **served** since it loaded (the node's `served_count` rose, or it was
  seen busy), at most `PlannerPolicy.unserved_protect_s` (600 s);
- for `serve_grace_s` after it was last busy (per unit in its `/residence` report, else
  the node's `LIVESTACK_SERVE_GRACE_S`, default 60).

A request may still evict a protected unit when the protection would outlast its own
**declared** wait budget (`Request.wait_budget_s`, which hostd sets from `/admit`'s
`wait_s`). A request with no wait declared has no budget to weigh: it is refused now and
asks again. Why: on xc-tower-ubuntu GPU1 a story run's critic (flash_next, 22 GB) and its
TTS (drama3, 19 GB, priority 25) took turns all morning, 24 swaps and 12 Strata loads in
41 min, flash_next evicted at 05:16:05 two seconds after a 57 s load, before it served.
`min_residency_s` had never protected anything a node reports: `RestPeer` placements
carried `loaded_at=0.0` ("loaded long ago"). The broker now stamps each reported placement
with when it first saw it resident (`HostBroker._stamp_lifecycle`); a unit present at its
first look at a node keeps the old floor, so a broker restart shields nothing. The
exclusive-lease drain's residency-floor check fires now for the same reason.
The lifecycle is kept per (unit, card), not per peer key, and "already resident" means
seen within `LIVESTACK_LIFE_WARMUP_S` (120 s) of the broker's start: one yakgrid-llm node
is reachable under two keys (its URL and `mesh://`), and keyed per peer a fresh load
reported under the second key read as already resident and was evicted 2 s into its
load (xc-tower-ubuntu 05:47:24, 4962b634). Deployed on xc-tower-ubuntu, zz-whitby and
zz-leaky (xc-setup c13e5dd; the key fix patched into the same `-served` copies).
An in-flight load (dispatched, not yet reported) is `served=False` too (361341db): a FLUX
depth load was evicted 65 s in, past its 60 s floor, before it served.
The wait a protected load imposes is `min(expected, until)`: until it serves, but never
past the end of its protection. At 08:11:23 a load 26 s from its unserved cap was weighed
as a 60 s wait (its serve grace) against a 59.7 s budget, and evicted.

### A split grant covers the real need, on cards nobody else was promised (2026-12-02)

xc-tower-ubuntu, 08:01-08:15 EST: the first FLUX.2 depth request after the morning's
restarts ended in a 503. The unit declares 38 GB and may split over the two 24 GB cards.
What actually happened, from the decision ledger and its snapshots (not stale
free-memory readings: the readings were right, and the refusal was deterministic, the
same split refused twice and seven times since 2026-12-01 23:46):

1. **The declared footprint was less than the worker needs.** The plan granted
   a46c4c2e 23.77 GB + 4bac2869 15.77 GB (shares summing to the declared 38 GB). The
   worker keeps 4 GiB free on the primary and 1 GiB on the other card (VAE, activations,
   the streamed text-encoder block, CUDA context), which left 19.47 + 14.70 = 34.17 GB for
   a transformer that holds 33.89 GiB (36.4 GB). The real need is ~43 GB: weights, each
   card's margin, and up to one indivisible block lost at each card's edge.
2. **Two admissions planned on one snapshot.** At 08:01:47.115 a plan gave a46c4c2e to
   flash_next (exclusive) and dispatched it; 0.23 s later another admission's plan, made
   on a snapshot taken before the first had recorded anything, gave the same card to the
   FLUX split as its primary. `plan_and_apply` ran unserialized on each admission thread.
3. **The retry loaded under the same grant.** The broker's warm call timed out at 180 s
   and kept the load as in flight (TTL 900 s); when the worker refused at 08:09:21 the
   facade's retry (e96940b0) was granted against that in-flight record, warmed under its
   old 34 GB split and was refused again at 08:14:53, and the stale `loaded_at` (08:01:47)
   made the 102 s-old second attempt read as 574 s old to the eviction rule.

The fix, in the engine:

- **One plan at a time** (`HostBroker._plan_lock`): snapshot, plan, and the record of what
  it decided (in-flight loads, evictions) are atomic; the HTTP calls to the nodes happen
  after the lock is released (a warm takes minutes, and a node may admit back). An evict
  that raises drops the in-flight records of the loads it aborts.
- **A worker says what it needs** (`livestack_node.grant.GrantTooSmall`): a load refused
  because the granted cards cannot hold it raises it with `needs`
  (`{"vram_bytes": n}`); the worker facade answers `/model/warm` with **507** and
  `detail.needs`. FLUX.2 (`imagegen/runtime.granted_need`) reports weights + margins + a
  block per card.
- **The process node learns it** (`ProcessNode.learn_need`): the unit's footprint is
  raised to the need (never lowered), labelled `footprint_source: worker-need`, and kept
  as a sample in the node's footprint store (below) for as long as the declared footprint
  it corrected stands. The broker plans the next grant for it; a
  request that cannot be given it waits (it does not evict higher-priority tenants).
- **A grant planned before the need was learned is not loaded under.** `begin()` asks
  again and the retry window (`grant_retry_s`) re-arms from the moment the need was
  learned (bounded: only a strictly larger need re-arms it).
- **A load its owner node reports over is over.** A process node reports `loading` per
  unit; a unit its owner reports neither resident nor loading drops its in-flight record
  once that is older than `LIVESTACK_IN_FLIGHT_SETTLE_S` (15 s), so the next plan is fresh,
  with a fresh `loaded_at`. Nodes that do not report `loading` are unchanged.

**A load still arriving is not evicted for an impatient request.** 56d28cdb let a
request evict a protected unit when the protection would outlast its own wait budget. For
a load still in flight (dispatched, not yet resident) that traded minutes of finished work
for nothing: the evictor still waits for its own load. On 2026-12-02 FLUX depth loads were
evicted 4, 7 and 9.5 minutes in (09:10:04, 08:43:30, 08:11:23) by flash_next requests with
under 60 s of budget left, each then waiting ~60 s for flash_next's own load. A `loading`,
unserved placement is now protected until it arrives, capped by `unserved_protect_s`
(600 s); the budget override still applies to residents (their floor and grace), which is
what it was written for. A request that cannot wait is refused and routed elsewhere
within its budget.

**Host memory is a tenant too (2026-12-02).** A process node reports its worker's measured
peak host memory (resident + swapped, the whole process tree) as the unit's `ram_bytes` when
the unit declares none (`process_node.worker_host_bytes`, `with_host_ram`; `host_ram_source:
measured-peak`), so the broker's host pool counts it: xc-tower-ubuntu's FLUX worker (~24 GB,
declared VRAM only) had been co-placed with flash_next's 37 GB pinned arena on a 62 GB host,
41 GB of swap and half the CPU in sys time (b6be79b7). Strata refuses a start (`NoRoom`) when
MemAvailable is under 90% of its `ram_gb`, and the request asks for room again.

**A grant that does not warm is re-planned, not refused.** When a process node's load under
a grant fails (FLUX ran out of GPU memory on a card that filled between plan and load), the
node reports the unit absent and asks the broker again every few seconds within its
`grant_retry_s` (default 300) before answering "grant did not warm this provider" (e96940b0).

**Routing waits for a declared unit (yakgrid-llm).** A need no unit on this node meets is
never refused for want of a live target while the fleet declared one recently: fleet units
are remembered per unit for 15 min (a restarting node that stays in the view with no units
no longer erases them), the wait runs with or without a live view, and a target refusing
connections before any byte is re-routed from a fresh view within the caller's budget
(25dacabe, aa8c489f). Proved through zz-whitby: a critic call sent as flash_next's node
restarted was served after 274 s, HTTP 200.

### Unit economics, declared

Measured on node-a 2026-09-19: evicting and reloading the 27B costs
**~50 s** end to end — and the planner protected it for 15 s (the default
`min_residency_s`) and tie-broke its reload at `1.0`, the same as the 0.6 B
embedder. A slow model that is cheap to evict is evicted by everything. Three
fields are now declarable per unit (yakgrid-llm unit file → `ManagedUnit` →
`/residence` → planner `Unit`):

* `min_residency_s` — anti-thrash floor in seconds. The 27B declares `60`.
* `reload_cost` — what a reload costs, on the planner's tie-break scale. The
  27B declares `4`.
* `priority` — an explicit claim on the card, outranking the tier-derived
  default (`_RES_TO_PRIO` gives every UNPINNED unit 30).

Absent values keep today's defaults exactly: a node that declares nothing
plans byte-for-byte as it did before the fields existed. When a young load's
floor is the only thing between a request and the device, the Defer record
says so — `residency floor: llm loaded 20s ago is protected for 60s` — a
wait, not a refusal of the request's worth. See
`examples/yakgrid-llm/llm-units.example.json` for the 27B declared with its
measured numbers.

## The reservation ledger (2026-12-02)

YakGrid used to plan from a snapshot (read free memory, decide, load later against a
different card). The host broker now keeps its own account across plans
(`node-py/livestack_node/reservations.py`, `GET /yakgrid/ledger` on hostd):

- **A grant reserves.** A split load reserves its grant on each card (`Load.budgets`, what
  a split worker sizes itself to), carried to the planner as `Placement.reserved` until
  the unit is resident; the planner charges an arriving load `max(share, reservation)`.
  FLUX depth was granted 15.77 GB on a card where its share was 14.23 GB, and the 1.54 GB
  between read as free. A single-card load reserves its footprint, as before.
- **A load commits before it starts** (`HostBroker._commit`). After the plan's evictions
  are dispatched and before the warm is sent, the broker re-reads the target cards from
  their nodes and waits, up to `LIVESTACK_COMMIT_WAIT_S` (60 s), for
  them to show the load's share free. If they do not, the load is not started, its
  reservation is dropped, a `commit_refused` event is recorded, and the request's grant
  becomes a deferral it can ask again within its budget. A card filling between grant and
  load (FLUX 07:00: GPU0 254 MiB free) now fails in a minute at grant time, not after a
  ten-minute load.
- **An eviction holds its memory until it is seen back.** An evicted unit's charge stays
  on the card as `releasing` (`WorldState.held`) until its node no longer reports it and
  the reading shows the memory returned; past `LIVESTACK_RELEASE_TIMEOUT_S` (120 s) it is
  dropped with an `eviction_not_released` event and whatever it kept is foreign.
- **Foreign tenants are never free.** Memory the ledger does not explain is a foreign
  tenant: `_World.free()` is now the ledger (capacity - reserve - placed units - headroom
  - held - foreign), with foreign reconciled from the reading. Measured free never adds
  room. A change beyond `LIVESTACK_LEDGER_TOLERANCE_BYTES` (512 MiB) is a
  `foreign_tenant` event; while a card goes unmeasured its last foreign figure is held.
- **Load times are measured** (dispatch to resident, `WorldState.load_s`), for the
  eviction cost below.
- **Across a broker restart** the ledger is rebuilt, not lost: measured load times are
  kept in `~/.cache/livestack/load-times-<host>.json`; a load a node reports running
  (`loading` with its `devices`) is adopted as in flight; foreign tenants and evictions
  not yet released are memory nothing explains at the first reading, counted, never free.

Host RAM: a loading unit's `ram_bytes` is reserved in the host pool (`_host_pools`) and
MemAvailable reconciles it, but the commit step does not gate on host RAM. A unit's
`ram_bytes` is a measured peak including swapped bytes, and MemAvailable counts no swap:
gated on it, FLUX depth (55 GiB peak while it stages bf16 weights) was refused at every
commit on a 62 GB host with 47 GiB available and swap to spare (2026-12-02 11:00-11:17),
and the flash_next eviction made for it was wasted. Measuring host RAM properly is part of
the measured-footprints proposal.

**Measured footprints, first step.** A process node (the FLUX depth facade) reads what its
worker's process tree holds on each card from the driver (nvidia-smi per-process) while a
unit is resident, keeps the per-card peak, reports it as the split's `shares` (never less
than the grant's share), and raises the unit's footprint to the total when it exceeds the
declaration (`footprint_source: measured-load`, kept in the footprint store while the
declaration stands). FLUX depth declared 38 GB and held 41.5 GB; the 6.2 GiB beyond its
share had been booked as a foreign tenant. The rest of the measured-footprints proposal
(host RAM peak, pinned memory, shape keys) is open.

**A credential is checked before a load (2026-12-03).** A facade whose worker requires a
bearer token names that token file as `caller_token_file`, and requests without it are
answered 401 before YakGrid is asked for room. The FLUX depth qualification's first request
carried no worker credential; it was admitted and loaded the 40 GB unit for five minutes
before the worker's 401.

**The footprint store and discrepancy events (2026-12-03).** A process node keeps its
measurements as samples in `~/.cache/livestack/footprints-<node>.jsonl` (config
`footprints_file`; `FootprintStore` in `process_node.py`, which ships as one file).
- **Samples:** one per load (its peak per card, host RAM, pinned), keyed by unit and card
  count, plus one at once whenever a load outgrows the figure, and one per refused grant's
  stated need.
- **Figures:** a unit's figure for a layout is the largest of its last
  `LIVESTACK_FOOTPRINT_WINDOW` (5) samples. It grows on a larger sample and comes down only
  after five smaller loads. Samples taken under an older declaration do not count.
- **Bounds:** the file is compacted past 2000 lines. A node's old `needs-<node>.json` is
  moved into the store once and renamed `.migrated`.
- **Events:** the node reports each resident unit's measured `held` per card. The broker's
  reservation ledger (`GET /yakgrid/ledger` events) records a `footprint` event when a
  unit's footprint changes, and a `footprint_discrepancy` event, naming the unit, the card
  and the difference, when what it holds and its footprint disagree beyond the ledger
  tolerance (512 MiB). Each is recorded once per change, not on every plan.

**Measured footprints, per layout, RAM without swap (2026-12-02).** The process node also
keeps, per unit: its peak device footprint per card layout (`footprint_by_cards`, e.g. what
FLUX held on 2 cards), which the planner uses for that layout (`Unit.footprint_by_cards`,
`_admission_need(unit, cards)`); its peak RESIDENT host memory from the worker's cgroup
(`memory.stat` anon + shmem: no swap, no page cache it read weights through), reported as
`ram_bytes` with `host_ram_source: measured-resident`; and its pinned bytes (`VmPin`/`VmLck`,
`pinned_bytes`). With the RAM figure free of swap, the commit step gates on host RAM again
for such units (MemAvailable must cover it). The old figure was resident + swap: 59 GB for
FLUX on a 62 GB host after it had been paged out, which no reading could meet.

### What a node records about its requests

Since openspec `yakgrid-learns-who-is-waiting` a process node writes one line per request to
`~/.cache/livestack/demand/node-<node id>.jsonl`: unit, `purpose` (`real` or `probe`), how long the
caller said it would wait (`wait_budget_s`, null when it said nothing), how long it did
(`waited_s`), whether the unit was cold, and how it ended (`served`, `refused` with the planner's
words, `gave_up` while waiting, `abandoned`). No caller identity, no content. It records only when
`demand_log_age_days` (config) or `YAKGRID_DEMAND_LOG_AGE_DAYS` is set, and keeps at most 4 files of
4 MB and that many days (`RequestLog`, the enforcer); `/health` `request_log` says whether it is on.
The broker's grant and defer records carry `wait_budget_s` too. To join the logs, each line has
`request_id` (`X-Request-Id`, the router's), `admit_id` (the id of the broker's decision record) and
`client_region` (`X-YakGrid-Client-Region`: the region of the first router the request entered; null
when it reached the node directly).

`node-<node id>-residency.jsonl` beside it, under the same switch and bounds, has one line per
residency decision (`note_residency`): `load` (`load_s`, `displaced`), `load_failed`, `unload`
(`idle`, `evicted`, `moved`, `worker_dropped`, `worker_exited`, `reclaimed`, `shutdown`, ...), and
every five minutes `keep` or `absent`. Each carries the state it was decided on (residents, idle time,
window, active requests, leases, free memory and that reading's age), `policy`, `probability`, and
`alternatives` where the node itself chose. A worker that dies is recorded when the node notices.
Why: a residency policy can only be replayed or trained on decisions that were kept, "do nothing"
included.

A health check must say so: `X-YakGrid-Purpose: probe`, or `"purpose": "probe"` in a speech
session's `start` frame. It is served like any request, but is not demand: it does not lengthen
the keep-warm window or count as a return. Unlabelled, a probe every five minutes keeps a unit
with a ten-minute window loaded all day.

Not seen yet: an HTTP caller that hangs up while waiting for admission is recorded as `served` or
`refused` when admission ends, because the node only notices once the worker is called.

### Eviction is priced in seconds

`planner._protected` weighs an eviction's cost against the deadline (wait budget) of the
request it is for:

- **Work in progress is not thrown away for an impatient request**: a load still arriving
  (only `unserved_protect_s` ends it), and a unit with requests queued for it
  (`Placement.queued`, from the node's queue), which serves them before the card switches,
  for at most `PlannerPolicy.batch_window_s` (300 s) after it loaded. One swap per batch,
  not per request (05:16, flash_next and drama3 swapped every minute).
- **An idle unit stays at least as long as its measured reload takes** after it was last
  busy (ski rental), as well as for `min_residency_s` and `serve_grace_s`.
- **The budget override** (56d28cdb) remains for units protection alone shields, but only
  when the eviction serves the request in time (its own measured load fits its budget) and
  throws away no more than the request is willing to wait (a victim still in demand costs
  its reload; FLUX, 550 s, is not evicted for a 300 s LLM call between review rounds).

- **Renewable protection is bounded for a waiting request.** Serve grace, reload time and
  a queue that keeps refilling end one `batch_window_s` after the request that wants the
  card began waiting (its floor and an arriving load still hold). First live run, 10:32:
  flash_next answered a critic call every 20 s, so its grace never ended and a FLUX
  painting waited behind it for 13 minutes.

- **A unit that is never idle is asked to step aside** (planner `Yield`, openspec
  `yield-busy-unit-to-waiting-request`). Once its protection has run out and only its room
  would do, the broker holds a unit drain for the waiting request: new calls go to the copy
  another host holds warm, admitted ones finish, and the idle unit is evicted. Only a unit
  that is less important by *declared* priority is asked (waiting never entitles an image
  job to stop dictation), and only when its node reports `can_yield` or the request has waited
  a minute (`yield_alone_after_s`): with a single copy in the fleet its callers are told to ask
  again, or declared priority would mean nothing. The drain names the
  request as `waiter`, closes with it, lapses in 30 s once the planner stops asking, and
  lasts five minutes at most. A copy under a drain is `fenced` in the fleet view, and does not
  count as another host's warm copy. Whole-device claims keep their own rules. xc-tower-ubuntu 2026-12-24: FLUX waited 25 min for an idle instant of
  `qwen4_35b` while two evictions lost the race to a new call. A lost race (the node's 409)
  is now a wait, not a planning fault, and no longer shows as `eviction_not_released`.

Two live fixes from the same run: a load the broker is still committing or sending is not
dropped as "ended" because its node, not yet asked, reports it not loading (10:31:14, the
card went back to flash_next mid-commit); and a split's room after evicting an exclusive
tenant is capped at the card less its reserve (a 25.77 GB share of a 25.77 GB card was
over budget the moment it was resident, and step 0 shed it at 10:30:03).

Tests: `node-py/tests/test_reservation_ledger.py` (08:01-08:15, 07:00, 05:16, 09:10 and
10:30-10:32 cases).
The larger items (fleet-level unit placement, footprints learned from measured loads, a
drain-and-restart operation) were built under
`openspec/changes/archive/2026-12-04-yakgrid-fleet-units-measured-footprints-drain/` (specs now in
`openspec/specs/fleet-unit-placement`, `measured-footprints`, `yakgrid-drain-restart`); the content store
as a weight source continues in `openspec/changes/yakgrid-weight-cache-content-store/`.

## Context-awareness: it plans against *measured* reality

Two things keep the plan tied to the real machine, not just declared estimates:

1. **Live device meters** (`meters.py`). Each node reports real memory in its
   `/residence` snapshot: `cuda_meter` uses `torch.cuda.mem_get_info` (driver-level
   free/total, counts **all** processes); `mlx_meter` uses `mx.device_info()` working
   set minus live MLX allocations (Apple unified memory). `attach(device_meter="auto")`
   picks one by backend, so a node becomes memory-aware on redeploy with no
   server-side change. The planner reconciles measured free against the configured
   budget and uses the **tighter** of the two — so an external process, a
   bigger-than-declared model, or an activation spike the static footprints miss
   cannot cause an OOM grant. When real free goes negative vs. the static model, the
   planner **sheds** idle, non-pinned, least-important units to relieve the pressure
   (`planner.plan` step 0).

   **Two things step 0 will not shed**, both learned the same way — by watching a
   27B load for 2m15s, get shed seconds later, and load again:

   - **A unit pending demand is waiting for.** The space frees, step 1 loads it
     straight back, and nobody is served in between. Measured on node-a
     2026-09-18, with three applications all requiring one abliterated 27B:
     loaded 21:54:21, evicted 21:54:23; loaded 21:56:50, evicted 21:56:51.
   - **The last tenant on a device, when nothing is pending at all.** Between
     requests there is no demand to protect, and a warm-on-start load lands
     exactly there: unit resident, queue empty, reconciled free negative because
     that unit is large. Shedding it frees space nobody asked for.

   A deficit with one tenant is a DECLARATION problem — that unit is bigger than
   the model assumed — not contention, and evicting the tenant fixes neither.
   Demand-driven eviction is untouched: step 1 evicts whatever a request needs,
   and will not evict a unit to make room for itself.

2. **Proactive reconcile loop** (`hostd`, `LIVESTACK_REPLAN_INTERVAL`, default 5 s).
   Planning is otherwise pull-based (it runs at each `/admit` — synchronously, *before*
   a load, so room is made first). The reconcile loop additionally re-snapshots and
   re-plans with no pending request, so YakGrid reacts *between* admissions:
   re-asserts the HARD_PIN floor, restores debounced SOFT_PINs, and sheds under
   measured pressure.

## Build hosts — the first *peerless* consumer (lodestar image builds)

The lodestar deploy tooling (`scripts/remote-build.mjs` in lodestar-platform) needs to pick
**which machine runs each `docker build`** — the same "where does this unit of work go"
question YakGrid answers for GPUs, over machines that run **no livestack node at all**.
That peerless case needed three additions, all generic:

1. **Config-declared units** (`LIVESTACK_UNITS`, `HostBroker(extra_units=)`). Units used to
   come only from peers, so `admit("build")` on a node-less broker deferred "unknown kind".
   Config units are merged in `snapshot()` with `setdefault` — peers stay authoritative.
2. **A broker-held lease ledger.** `_hosted_has_room` always saw an empty house for hosted
   devices because *placements* also came only from peers. Now a grant on a hosted device
   checks out a lease (`/admit` returns `lease_id`), the client heartbeats it
   (`POST /lease/{id}/heartbeat`) and releases it (`POST /lease/{id}/release`), and the
   broker expires leases past `LIVESTACK_LEASE_TTL_S` (default 120 s) inside `snapshot()` —
   a dead leaseholder must not hold capacity. The ledger is the *only* place the broker is
   authoritative over a client; it is deliberately soft state (a broker restart briefly
   over-admits; leases re-check out).
3. **A health prober** (`LIVESTACK_PROBES`): per-device shell commands run on the reconcile
   loop — exit 0 keeps the device a candidate, anything else gates it (`available=False`)
   and demand fails over to the next arch-matching host. `POST /devices/{id}/health` is the
   same gate set by hand; `/status` shows both under `"hosted"`.

A **build broker** is then just a peerless `hostd` (`LIVESTACK_PEERS=none` — the explicit
opt-out from the localhost GPU seeds). The live one runs on node-e as systemd unit
`livestack-buildd` (port 8800, env in `/etc/livestack/buildd.env`, log
`~/livestack/node-py/buildd.log`), declaring each lodestar build host as a hosted device
whose id equals its key in lodestar's `deploy/build-hosts.json`:

```
LIVESTACK_UNITS={"build": {"priority": 20}}
LIVESTACK_DEVICES={"node-e": {"hosted": true, "concurrency": 1, "cost_bias": 0,
                                  "labels": {"arch": "linux/amd64"}},
                   "node-c":  {"hosted": true, "concurrency": 1, "cost_bias": 2,
                                  "labels": {"arch": "linux/amd64"}}}
```

The tracked `node-py/buildd.env` is an example with placeholder host names; never run a live
broker on it. A systemd drop-in (`livestack-buildd.service.d/10-host.conf`) points the live
unit at `/etc/livestack/buildd.env` and at a pinned, detached checkout
(`~/.local/share/livestack-buildd/src`), so a sync or edit of the shared `~/livestack` cannot
change it. It sets its own `LIVESTACK_LEDGER_DIR`: without one it shares ledger files with the
`livestack-hostd` on the same host. To update, check out the new commit there and restart.

The unit's source is `node-py/deploy/livestack-buildd.service`; it runs `node-py/.venv`,
which `node-py/scripts/setup-venv.sh` creates or repairs. The unit refuses to start on a
missing or incomplete venv and lands in `failed` after five tries instead of restarting
forever: lodestar's `remote-build.mjs` falls back to the static default host whenever the
broker does not answer, so a looping broker is otherwise invisible (it looped ~85k times,
2026-09-29..10-02, after an untracking commit deleted the venv's `bin/`).

`cost_bias` encodes *preference*, same knob as the vendor endpoints: node-e (native
amd64, datacenter ship path) is the default; node-c is next; a slow cross-arch host would
carry a bigger bias as overflow-only. `selector={"arch": "linux/amd64"}` on the request is
the arch match — the planner's label selector, nothing new. The probes are the same checks
`remote-build.mjs` preflights (ssh + docker + repo + disk). The client contract: **broker
down, deferred, or granting an unknown host ⇒ the client falls back to its static default
host** — a prod deploy is never blocked by this broker.

## Hosted backends — arbitrating somebody else's GPU

A **hosted backend** is a vendor endpoint (Qwen3-ASR on Alibaba Model Studio, a
managed STT API) declared as a `Device` with `hosted=True`. It has **no
residency**: nothing loads, nothing evicts, nothing idles out, and it can never
be a preemption victim or satisfy a HARD_PIN floor — a pin means "a warm local
replica", and a hosted device holds nothing.

What it does have is a **concurrency ceiling**, a **price**, and an **uptime**,
so it is scheduled by lease count rather than by bytes:

| Field | Meaning |
|---|---|
| `hosted` | marks the device as having no residency |
| `capacity["concurrency"]` | max in-flight leases; absent means unmetered |
| `cost_bias` | added to every placement option on this device |
| `available` | health gate; an unavailable backend is not a candidate |

`cost_bias` is the whole policy, in one number:

- **negative** — the hosted backend is the **default**. It beats even a warm
  local replica (cost 0), which is how interactive ASR moves off the card and
  leaves it for `align`/`diarize`/`chipgen`. That is a capacity win, not just a
  vendor swap: the contention YakGrid was built to arbitrate largely disappears
  when the interactive tier stops needing VRAM at all.
- **positive** — **overflow only**. The GPU is preferred; the endpoint absorbs
  what would otherwise force a load, a preemption, or a `Defer`.

Declared in `LIVESTACK_DEVICES` (hosted rows carry no vram and are never
discovered, since nothing on the host reports them):

```json
{"qwen-sg": {"hosted": true, "concurrency": 8, "cost_bias": -1,
             "labels": {"region": "apac-sg"}}}
```

Health is set through `broker.hosted_available[device_id]`. A rate-limited or
down endpoint simply stops being offered and demand lands on the GPU — there is
no other special case anywhere in the planner.

**What it does not decide.** YakGrid arbitrates work running *on a host*. A
client far from the host should call the vendor directly rather than round-trip
through a broker to be told to — routing a phone's audio through Nanjing to
reach Singapore is slower than either leg. YakGrid's job is the fleet's use of
the endpoint (batch ingest, chipgen), and the shared policy for when the API is
preferred; it is not a proxy.

## Leak detection — when eviction does not return the memory

YakGrid plans against *measured* free memory, which protects it from footprints
that under-declare. It does not protect it from a node that has already evicted
everything and still holds the VRAM.

That happened on 2026-08-04: a polytts node reported every unit
`resident: false` while its process held **14.7 GB** in PyTorch's caching
allocator. Declared state said "nothing resident", the driver said "full", and
the planner had no lever — you cannot evict what is already evicted. polyasr on
the same card then failed every request with `CUDA out of memory. Tried to
allocate 2.00 MiB`, which reached users as empty transcripts and a 500 on batch
recovery. Nothing in the system could state the condition.

Two additions, both in `meters.py`:

- **`cuda_self_meter()`** — what THIS process holds, split into live tensors
  (`allocated_bytes`) and the allocator's reserved-but-unused pool
  (`reclaimable_bytes`). `cuda_meter` answers "how full is the card";
  this answers "who is holding it, and is any of it reclaimable".
- **`leak_signal(self_usage, resident_footprint_bytes)`** — names the gap when a
  process holds materially more than its resident units explain. Default slack
  1.5 GB, because kernels, activation and fragmentation cost real memory no
  footprint declares, and a signal that fires on healthy nodes is one people
  learn to ignore.

Both surface in `GET /residence` as `process_mem` and `leak`, so the condition is
visible to the broker and to anyone reading a node — an hour after it starts
rather than after a neighbour dies. `/fleet` passes them through per node,
alongside `snapshot_age_s` — which ages the **snapshot**, not the roster: an
announce refreshes `unseen_seconds` while the node itself has not been read
since, and a reader that cannot tell them apart shows a wedged node's last
residence as current.

`meters.host_mem()` adds the third number: **system RAM**, and this process's
RSS of it (`total_bytes` / `available_bytes` / `process_rss_bytes`, stdlib only —
psutil when the process already has it, `/proc` on Linux, `vm_stat` + `ps` on
macOS, memoised 2 s because `/residence` is polled). VRAM is what YakGrid
arbitrates; it is not all a node occupies, and a view built from device meters
alone shows a machine as empty while it swaps. The MLX meter now also reports
`unified: true`, because on Apple silicon those bytes ARE the host's RAM and a
consumer that adds the two reports a machine with twice the memory it has.

### The lever: `POST /model/reclaim`

Detection alone could not have fixed that outage. YakGrid's only lever is
evicting **units**, and the leaked memory belonged to no unit — it was already
evicted. Only the owning process can hand its allocator pool back, so the node
facade exposes `POST /model/reclaim`: it runs `gc.collect()` + the backend's
`freeing.free_cuda()` / `free_mlx()` / `trim_ram()` **on the GPU executor** (so it
cannot race a load or a generate) and reports before/after, so the caller can see
whether anything actually came back rather than assuming.

**`empty_cache()` alone does not pull that lever, and for a month it did not.**
It releases a SEGMENT, and only one with no live block in it — while PyTorch
allocates **cuBLAS workspaces through the caching allocator**, per (device,
stream), referenced by no Python tensor. Measured on node-a 2026-09-08,
on a polyasr node that had served a few requests and then evicted every unit:

```
reserved 3456.1 MB   allocated 9.6 MB   segments 2
  after empty_cache()                 -> unchanged, nothing returned
  after _cuda_clearCublasWorkspaces() -> allocated 0.0 MB
  then empty_cache()                  -> reserved 0.0 MB, all 3.4 GB returned
```

9.6 MB of workspace pinned 3.4 GB. `freeing.free_cuda()` now synchronizes,
clears the workspaces, then empties the cache — in that order, because the
workspaces go back to the allocator and any kernel using one must have finished.

Two readings were lying about it, and both are fixed. `reclaimable_bytes` was
`reserved - allocated`, which counted 3.4 GB nobody could return; it now means
what its name says (free bytes in wholly-free segments), and the bytes stuck
behind a live block are reported separately as **`fragmented_bytes`**. And the
broker pulled the lever on a fixed 120 s clock, believing the number each time:
265 identical `freed=0.0GB` lines in 14 h — the 92,089-line shape again. It now
**backs off per peer while nothing comes back**, doubling to
`LIVESTACK_RECLAIM_BACKOFF_MAX` (1 h), and resets the moment the leak changes.

The broker closes the loop in its reconcile pass: `sweep_leaks()` asks any peer
reporting a `leak` to reclaim, **before** planning — reclaimed memory changes what
fits, and a plan built against a card that is about to gain 14 GB would evict
things it does not need to. Throttled per peer (`LIVESTACK_RECLAIM_INTERVAL`,
default 120 s), because reclaim touches the GPU executor and a node whose pool
does not come back is reporting a genuine leak rather than a stale cache — worth
a log line, not a tight retry loop. One peer failing never stops the sweep.

So the guarantee is now: **YakGrid prevents over-subscription, detects
unexplained memory, and asks the one process that can release it to do so.** What
it still cannot do is stop a process from leaking in the first place.

## Replay fidelity, and the deploy gate (2026-12-03)

`python -m livestack_node.replay_plan --name decisions-<host> --since <s>` re-runs every
recorded plan on its stored snapshot. Replaying the build that made the decisions must
reproduce them exactly. Until 2026-12-03 it did not: `snapshots.world_from_json` wrote every
WorldState field but read back eight. Host RAM pools and reserve, device leases, the ledger's
held bytes and load times were lost, so a plan that deferred flash_next on host RAM replayed
as a grant (83 of 426 plans on xc-tower-ubuntu). Every field now comes back, and
`test_snapshots.test_every_world_field_survives_a_round_trip` fails when a field is added
without a way back. After the fix, xc-tower-ubuntu replays the last hour (501 plans) and the
last 6 hours (1538) with 0 mismatches.

**The deploy gate:** before a broker is restarted onto a new build, replay every decision the
running build made since it started (`--since` = its uptime) with the running build. It must
show 0 mismatches. Then replay the same decisions with the new build. Any difference there
is a behaviour change, and must be the intended one.

## Publishing the initial fleet inventory

An observer can receive registrations in stages. A seed can answer before
any of the models used by the router have announced themselves. On a
controlled handover, first check the service classes actually ready together
on `GET /fleet`. An observer serving language and vector traffic can set
`LIVESTACK_FLEET_STARTUP_CLASSES=llm,embed`. Leave it unset for an observer
without a required set. Supply at most eight comma-separated names from
`units[].attributes.class`. The setting applies only to observe mode.

For the first 30 seconds `GET /fleet` reports HTTP 503 with
`fleet_registration_pending` and the missing classes until they all appear
in the same view on fresh, ready nodes. A first inventory already being
measured can separately return `fleet_inventory_pending`. Use `GET /peers`
to distinguish registration from measurement. Announcements still work and
the discovery check issues no extra probes. If a service stays missing after
the window, the ordinary inventory reports `fleet_registration_incomplete`
and `missing_startup_classes` until coverage is reached. Once covered, later
changes in availability are immediately visible under the ordinary rules.

The setting does not change admission or authorize any target. Check the
exact model attributes after activation, replay placement decisions before
every switch and retain the previous pin for rollback. A missing service
after the window requires investigation.

## Restarting the host broker: drain it first (2026-12-02)

    node-py/examples/yakgrid-llm/safe_restart.py --broker http://127.0.0.1:8799 --wait-s 600

`POST /yakgrid/drain` on hostd fences new admissions (answered `granted: false`,
`retry_after_s: 5`, which the process-node facade and yakgrid-llm ask again on within the
caller's budget), lets the admissions already waiting inside the broker finish, and reports
`drained` (`GET /yakgrid/drain/{id}`); only then is the broker restarted. A drain past its
deadline is `timeout` and lifts the fence without acting. `GET /yakgrid/admissions` shows how
many are in progress. Both callers also ask again when the broker does not answer for a
moment (its restart). Why: a hostd restart dropped an admission waiting inside it and a
FLUX painting's round 3 got "YakGrid admission unavailable". In-flight loads survive the
restart (the ledger adopts them).

A service manager may also stop linked services when it restarts the broker.
On December 22 the broker on zz-joe reported zero admissions while its
speech recognition facade was still working. A restart propagated to both
speech services and the recognition service exceeded its stop deadline.
Use `--broker http://127.0.0.1:8799 --check` on the broker host to check
the whole scope. The guard resolves the local systemd reverse dependencies
and requires a registered listener owned by each active service. It waits
for them to be idle before draining and checks again before restart. An
unidentified service or shared socket blocks handover. The guard verifies
health after activation. A request can still arrive between the last check
and service manager dispatch.

Scopes, durability and owners (2026-12-03, `drains.py`). `POST /yakgrid/drain {scope,
target, reason, deadline_s, owner}`: scope `broker` (every admission), `unit` (target: a
kind) or `node` (target: its URL; fences the kinds the catalog says it serves). A card
drains through an exclusive lease. Records live in `drains.json` beside the decision
ledger and survive a restart: a broker drain is closed by the restart it was for (`done`
if it was `drained`, `interrupted` if the broker went down while admissions were still in
progress); a unit or node drain keeps fencing across a broker restart, because the node it
guards may be mid-restart too, until its requester closes it with `DELETE
/yakgrid/drain/{id}?outcome=done` (or `cancelled`) or its deadline passes (`timeout`, with
`blocked_by` naming the kind and owner still in flight). A fenced admission is answered with
the `drain_id`. Owners are told: the owners of admissions in scope when the drain starts
(`owner` in the body, or `X-YakGrid-Owner`) get `drain-started`, and they plus every owner
refused during it get `drain-ended`, through `LIVESTACK_DRAIN_NOTIFY_CMD` (one JSON
document on stdin: event, drain, owners; unset, the broker only logs).

A resident LLM request can reach the serving queue without asking the broker to
load a model. The facade reads the same local `drains.json` before issuing each
ticket. Configure the facade and local hostd with the same ledger directory
and the same advertised node URL. A matching node or unit drain returns HTTP
429 with `detail.error=draining`, the drain ID, reason and retry interval.
The demand row carries the drain ID. Work already queued finishes normally.
A broker-only restart leaves resident service available. The reader accepts a
missing first ledger, keeps one snapshot across atomic writes until its file
identity changes and rejects malformed or oversized snapshots (over 1 MiB)
with HTTP 503 and `drain_snapshot_unavailable`. Investigate the shared ledger
before starting a new drain if that diagnostic appears.

The broker carries out the action itself (2026-12-03, `drain_actions.py`). `POST
/yakgrid/drain {scope: node, target, action, ...}`:
- `restart`: restart the node's service, then wait until its `/health` answers and its
  capability is ready.
- `stop`: stop it, and wait until it no longer answers.
- `switch-release` with `release: {name: <x>.conf, content}`: write that drop-in, reload,
  restart and verify. If the node does not come up, the drop-in is removed and the old
  release restarted (`rolled_back`).

The service acted on is the one the node reports (`service` in its residence), so an action
reaches only a process that registered with this broker.
- **systemd:** a node reads its unit from its own cgroup.
- **launchd:** a node reports `launchd:<label>` (from `XPC_SERVICE_NAME`). Only `restart` is
  carried out there (`launchctl kickstart -k`). Stop and release switches are refused by name,
  because a launchd release switch edits the plist.
- **Older nodes:** for a local node that reports nothing (a process node older than service
  reporting), the broker reads the service of the process listening on the node's port.
- **Otherwise:** the drain is refused with 409 and says why.

States run `fencing` → `drained` → `acting` → `verifying` → `done` | `failed` |
`rolled_back`, and the fence holds until the end. A broker restarted mid-action records the
node drain `interrupted`.

A node or unit drain is `drained` only when the nodes in its scope are idle by their own
counters too (`load.in_flight`, units `busy`/`loading`), asked by the drain driver off the
request path. A painting admitted minutes ago holds no admission at the broker, and a
restart would otherwise cut it. A node that refuses the connection counts as idle; one that
does not answer in time counts as busy. What still runs is in the drain's `node_busy`, and in
`blocked_by` on timeout. Every fenced admission is a `defer` in the decision ledger with its
`drain_id`.

A request still waiting inside the broker for room (`wait_s`) is not work in progress: when a
drain covering its kind begins, it is answered `draining` with `retry_after_s` and asks
again within its budget. Otherwise a FLUX painting waiting with `yakgrid_wait_s: 3600` would
keep a broker drain, and so every admission on the host, fenced for an hour.

`{scope: broker, action: restart}` restarts the broker itself once drained. It first writes
its reservations and releasing evictions into the drain record (`handoff`); the broker that
starts reloads them before its first plan and records the drain `done`.

## "Restart when you are done with this": the broker does it itself (2026-12-30, `restarts.py`)

    python -m livestack_node.restarts ask --by YOU --why "new release" [--service yakgrid-image]
    python -m livestack_node.restarts list | cancel ID --by YOU | wanted      # --broker for another host

A guard that refuses while a job holds the card leaves somebody watching for a gap. On zz-whitby the gap came once, and
the next training of the same series took the card first. A standing request stays with the broker: it restarts itself,
or the named service, once the work now running is done. `safe_restart.py --broker URL --when-done WHY --by YOU`
leaves one when a leased card stops it (exit 4). Without that option it names the command.

**What happens.** `waiting`: nothing is held back, and new work is taken as usual. When the jobs that ran at the time of
asking have ended, the state is `holding`: no new work starts. Both happen in one step. Every lease, share and model
load asks `Keeper.gate` under one lock (`HostBroker.entry`) before it begins, and the same call notices that the work
awaited is over, whether by release or because its holder died. The next job cannot slip in between. The broker then runs the
checks of `safe_restart.py` (the services systemd restarts with it are known, theirs, idle), orders the restart, and
the next process verifies that they answer before it says `done`. What the guard cannot read is never restarted.

**Callers in line keep their turn.** They are not refused for the hold:

- `exclusive_run` and `exclusive_lease` of this release are told at once (`{"state": "held"}` with the reason, `about_s`
  and `at_most_s`) and ask again under the same id, also when the restart or a crash cuts their connection.
- A model load is answered `draining` with `retry_after_s`. Facades of every release ask again on that within their budget.
- An older `exclusive_run` waits on its open connection until the process ends, and then gets the reason and exits 75. An older
  `gpu_run` plans again on that and comes back (tried with c11d88b0 and 6c77db53). Started by hand without `gpu_run`, it ends there.
- The turn of each is kept for 45 s after the restart, by request id, or by owner and card for one that comes back
  under a new id. One that never comes back costs the card those 45 s.
- Planners of every release see the host's cards as leased by "a restart of its broker", so jobs go to another card or wait.

**Leaseholders** read `restart_wanted` in their heartbeat answer, and `exclusive_run` prints it. Nobody is stopped. A job
that can continue later may end at its next checkpoint: `python -m livestack_node.restarts wanted` exits 0 when it would help
(`YAKGRID_BROKER_URL` is in the job's environment).

**Several cards, shares, short jobs without end.** The request waits for the jobs of the moment it was made, whole cards and
shares alike, while other cards go on taking work. Once those have ended nothing new begins, so a stream of short jobs
cannot starve it. A job that began meanwhile is left to finish, for 5 minutes (`--hold-minutes`, 30 at most). If it takes
longer, the hold is lifted, the work goes on, and a new round begins after 10 minutes (then 20, 40, 60), for the jobs that
run then. So a long job beside it costs idle minutes, never idle hours. With long jobs overlapping on two cards all day it
may never find its moment.

**A job that never ends** lets the request lapse after 24 h (`--expires-hours`, 7 days at most): `expired`, naming who still runs.

**One request per target.** Asked again it is the same one, with the later expiry and both names. Whoever asked may cancel it, others
with `--take-over`. It is kept in `restart-requests.json`, and any start of the broker, after a crash or a reboot too,
meets a request for the broker. A request for a service goes on waiting. It is shown on the fleet page, in `faults list`, and in
`GET /yakgrid/admissions`, `/yakgrid/faults` and `/yakgrid/restarts`.

**A named service** waits for that service's own requests, and is then restarted by an ordinary node drain. A job that has
leased its card is no reason to wait. A service never seen idle for 10 minutes is fenced and left to finish.

Why a request is no drain state: facades of every release read `drains.json` and refuse service on a state they do not know, and
an older broker would take an unknown option on `/yakgrid/drain` for a drain that begins now. On `/yakgrid/restarts` it
answers 404. The request opens an ordinary drain when its moment comes.

A drop-in and `daemon-reload` for a new release must be in place before asking: the restart runs whatever systemd has then.

`safe_restart.py` reads a facade's 503 `device_busy` as busy once the broker's lease list names the holder, and as
idle when the card is out of service and the facade says it is well itself. Without either it is unreadable, as before. It also refuses while any
job holds a whole card, facade or not: a runner gives a silent broker 20 s.

## Restarting yakgrid-llm: only through `safe_restart.py`

Process-node facades too (2026-12-03): they report each unit `busy` rather than a queue,
which the guard now reads (before, it refused every one as unreadable). And a node restart
can fence the node at its host broker while it waits, so new work stops arriving:

    yakgrid-llm-safe-restart --base http://127.0.0.1:8210 --unit yakgrid-image --wait-s 600 \
        --fence http://127.0.0.1:8799 --node-url http://100.64.0.18:8210/livestack

The node drain is closed `done` after the restart answers, `cancelled` on any other exit.

Or hand the whole restart to the broker (2026-12-03, the default now for process nodes):

    yakgrid-llm-safe-restart --broker-acts http://127.0.0.1:8799 --node-url http://100.64.0.18:8210/livestack

It opens a drain with action `restart`. The broker fences the node, waits for its work,
restarts the service and verifies it. The client only prints the states and exits 0 on
`done`.

A node never asks the broker's `/fleet` (2026-12-03). `/fleet` probes every node's
capability, and a process-node facade's capability asked `/fleet` whether its card was
under an exclusive lease: on xc-tower-ubuntu the two fed each other until every broker
worker thread waited on a 3 s probe, `/yakgrid/admissions` took 40-60 s and four node
drains were opened by requests whose callers had already timed out. Nodes now read
`GET /yakgrid/device-leases` (async, one SQLite read; `/fleet` only from a broker older
than it), and the drain and admissions endpoints are async, so they answer when the
broker is busiest.

**Never `systemctl restart yakgrid-llm` by hand.** Use the guard:

    node-py/examples/yakgrid-llm/safe_restart.py [--wait-s 600] [--check]

It asks the node itself whether anything is in flight and refuses (exit 3) when it is:
the facade's own count (`/livestack/capability` `load.in_flight`, source `server`, which
includes requests this node FORWARDED to a peer), each unit's queue (`/livestack/residence`
`queue.in_flight` / `queue.waiting`), and any unit loading (`/health`). An unreadable node
is refused too (exit 2). Idle must hold for `--quiet-s` (default 10 s) before it restarts;
`--wait-s` waits for idle, bounded at 3600 s. Then it waits for `/health` again.

On December 22 two cold calls lost their connections during a handover despite
a drained broker and empty engine queues. Calls waiting for a placement by
requirement can precede both counters. Use the updated guard from the release
being installed. It reads `requests_open` in the capability load and in
`/health` across the whole HTTP lifetime. This includes the internal chat that
a classifier opens. Only a zero count is idle. A node drain also defers new
cold admissions and records its ID on the refused demand.

A worker can be idle while another workload owns the memory the model
would need to load again. A direct local yakgrid-llm guard reads the
broker's `/yakgrid/capacity` before fencing and just before dispatch.
The broker must report the matching host, device and residents on its local
monotonic clock within 30 seconds. Its host RAM balance already accounts for
job reservations. A resident model needs only the positive difference between
its declared RAM and measured holdings. A shortfall or lease returns 3.
Unreadable evidence returns 2. On either, keep the running model and let
the jobs finish. An idle check is advisory. Verify actual completions after
a restart because this check makes no reservation.

For a legacy LLM the guard verifies that the Linux listener has no open clients.
Run it on the service host in the listener's network namespace, with the default
loopback base. A persistent connection can delay an upgrade. Never disconnect a
client to get a quiet window. Keep the broker fence active through verification.

Why (2026-12-02): two restarts judged idle from the journal ("no `POST /v1` line in 90 s")
cut a live run: a critic call got a 503 on one node, and another node refused connections
for 100 s. An access-log line is written when a response starts, so a generation that
began earlier is invisible to it, and a forwarded request is in no local queue. The guard
narrows the race with a request arriving in its last second; it does not close it.

## How a server joins (zero ceremony)

```python
from livestack_node import attach
manager, coordinator = attach(
    app, host_id="node-d", kind="polyasr", units=units,
    idle_seconds=180, coload=True, gpu_call=gpu_call)   # device_meter="auto"
```

`coload=True` (ASR's co-resident units) vs `False` (one-model-in-VRAM TTS engines) and
which unit is HARD_PIN are the only things that differ between servers.

### A node on the CPU: `backend="cpu"`

GPU is the scarce resource here, and some models do not need one: a small
embedder can answer in milliseconds on a desktop CPU. `attach(..., backend="cpu")`
says so ONCE, in the code that knows it, and three things follow:

- every unit's `attributes.backend` is set to `"cpu"`, **overwriting** any
  declared value — a unit file claiming `cuda` beside a CPU process is the
  lying attribute, and would route a `backend=cuda` request to a CPU;
- the node's device is `{machine}/cpu`, never a card's UUID (which an
  importable torch on a GPU host would otherwise derive), so the planner models
  its units on a device of their own and **never evicts a GPU unit to make room
  for one**;
- the device meter is host RAM (`capacity`/`free` = total/available), and CUDA
  activation sampling is off.

A consumer then states the need in the ordinary grammar —
`require:class=embed,backend=cpu,model=<id>,quant=q8` — and a GPU embedder (the
vLLM `class=embed` units, which declare no `backend`) can never satisfy it,
because an undeclared attribute is not satisfied. Passing any other backend
only stamps the attribute; device identity is unchanged.

**The fleet's only embedder is EmbeddingGemma 2 at 512 dimensions** (owner
decision 2026-10-12) -- see "The fleet embedder" below. The generic ONNX CPU node
`livestack_node.embedding.serve` stays as framework (it has no default model:
`YAKGRID_EMBED_MODELS` is required, and nothing in the fleet should set it);
`serve_gemma` is the node to deploy. `POST /v1/embeddings`
(OpenAI-shaped, `encoding_format: "base64"` for compact float32), ONNX Runtime
on the CPU, one text per inference (q8 quantizes activations per tensor, so a
batched text's vector would depend on its neighbours). Deployment and how to
add a host: benchday `docs/cpu-embedder.md`.

### The fleet embedder (the only one)

Every embedding in the fleet is `google/embeddinggemma-2` at 512 dims, asked of
the gateway -- never an address, never Ollama / TEI / a cloud provider:

    POST http://100.64.215.1:8188/v1/embeddings       # YAKGRID_URL overrides
    {"model": "require:class=embed,model=google/embeddinggemma-2,dim=512",
     "input": ["..."]}

- A bare `model: embeddinggemma-2` (or `google/embeddinggemma-2`) is derived
  into `class=embed,model=google/embeddinggemma-2` (`request_language.EMBED_MODEL_ALIASES`),
  so a node's own small embed unit cannot swallow it.
- A `/fleet` fetch (gateway embed view, router view) may take 3-15 s on the
  federated broker; the cap is `YAKGRID_FLEET_FETCH_TIMEOUT_S` (default 20). The
  old 3 s cap read a slow answer as "no fleet view" / `503 nothing satisfies`
  (2026-11-14). The router refreshes its view in a thread by default (5 s).
- `model` must START with `require:`. A `yakgrid/` prefix means the gateway sees
  no requirement and answers 400 "N embedding models meet this need"; a bare
  `class=embed` is refused as ambiguous.
- At most 16 texts per call; clip each to ~1800 characters (the slot is 2048
  tokens, longer is HTTP 413); retry socket errors / 503 up to 3 times.
- Check the response `model` is `google/embeddinggemma-2` and every vector has
  512 floats; otherwise throw a named error, never return `[]` or zeros.
- TypeScript: `embedTexts` / `generateEmbedding` in `@livestack/llm-utils`
  (`llm-utils/src/yakgrid-embedding.ts`) does all of the above, cached on disk
  under `.embedding-cache/embeddinggemma-2-512`.

### Private local seed embed nodes on a router (`YAKGRID_EMBED_SEED_PEERS`)

A machine that runs its own embedder locally and wants it **private to itself**
(other machines can use the fleet, never this machine's local model) runs the
node on loopback without broker registration:

- Node: `serve_gemma` (or any `livestack_node` `attach(..., kind="embed")` server)
  bound to `127.0.0.1` with `LIVESTACK_REGISTER=0`. Because it never announces to
  a broker, it never appears in any shared `/fleet` view.
- Router: `YAKGRID_EMBED_SEED_PEERS=http://127.0.0.1:18230` (comma-separated base
  URLs). The router reads each seed's real unit `attributes` from its own
  `/livestack/residence` and fitness from `/livestack/capability` (cached
  `YAKGRID_EMBED_SEED_TTL_S`, default 5 s), never hardcoded attributes, and
  combines them with the broker `/fleet` embed nodes. Seeds still serve while
  the fleet broker view is unreachable; candidate order and failover across
  same-model nodes use `NetDistance` as usual. Other machines' routers neither
  know the seed's address nor can dial a `127.0.0.1`-bound node on this host.
- `scope` grants on embeddings: a broker node row carrying a `scope` owner grant
  (`LIVESTACK_NODE_SCOPE`) is only offered by `pick`/`pick_all` to callers whose
  resolved owner `_scope_admits` (`owner` or `owner:...` namespace). The router
  derives that owner from the caller's bearer principal via `resolve_owner`;
  anonymous callers never match a scoped node, and a fixed-owner token cannot
  assert another owner via `x-yakgrid-owner`. Background `NetDistance` pings fall
  back to `/livestack/health` when bare `/health` answers 404 (standard facades
  mount under `/livestack`).

Vectors of any other model or dimension are a different space: a store holding
them is dropped and re-embedded, not mixed.

### Image input (describe a screenshot)

Image understanding is a chat completion with an `image_url` part, asked of the
same gateway. The part derives `vision=true` (`request_language.derived_requirements`),
so a plain `require:class=llm` already lands on a unit that can see. Callers that
want to state the need anyway:

    POST http://100.64.215.1:8188/v1/chat/completions   # your fleet's gateway (placeholder address)
    {"model": "require:class=llm,vision=true",
     "messages": [{"role": "user", "content": [
       {"type": "text", "text": "Describe this screenshot."},
       {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}]}]}

`vision` is derived by the engine, never hand-declared: llama.cpp when the unit's
`mmproj` file exists, Strata from the run config's `vision` section, and vLLM unless
`--language-model-only`. Today that is `inkling_mini` / `inkling_mini_long`
(Inkling-2-Mini plus `mmproj-F16.gguf`) and `flash_next`. Verified 2026-12-02:
an image request to `inkling_mini` got an accurate description in 2.9 s.

### Structured output: `structured_output=true`

A request whose answer must have a shape (a llama.cpp GBNF `grammar`, a `json_schema`,
or `response_format` of type `json_object` / `json_schema`) needs a unit whose engine
ENFORCES it. YakGrid derives `structured_output=true` from those body fields, and a
caller may also state it: `require:class=llm,params_b>=20,structured_output=true`.
llama.cpp units derive `structured_output: true`; Strata units derive `false` (Strata
ignores the fields, so `flash_next` answered such a request with free text). vLLM's
`structured_outputs` field does NOT derive it: decision heads send
`structured_outputs.choice` to Strata on purpose and score the label from logprobs.

### A multimodal embedder: `livestack_node.embedding.serve_gemma`

EmbeddingGemma 2 (text, images, video frames; 768d truncatable to
512/256/128) behind the same `POST /v1/embeddings`. Unlike the ONNX node it
wraps a pinned **llama-server** (GGUF + mmproj) the way `yakgrid-llm` wraps
vLLM: one `class=embed,modality=text+image` unit, engine started on demand and
stopped when idle. `backend` is `cpu` or `vulkan` (`YAKGRID_GEMMA_BACKEND`,
card chosen with `YAKGRID_GEMMA_VK_DEVICE`; no CUDA toolkit needed, only
`libvulkan-dev` + `glslc` to build the engine). A Vulkan card has no meter
here, so the node reports none rather than a wrong one.

Facts that cost a diagnosis (spike, node-f, 2026-10-12): frames are GPU work
(~100 ms on one RTX 2070 vs ~1.55 s on 4 CPU threads); the engine's `-b`/`-ub`
must cover the longest input in tokens (default 512 answers a long Chinese
chunk with HTTP 500); only `data:image/` URLs are accepted because the engine
would fetch a remote URL itself; `workload=query|bulk` selects an admission
lane and a full lane answers 503 `busy` naming itself. Env, wire shape and
limits: the module docstring. Tests need the real engine
(`tests/test_embedding_gemma_node.py`, skipped without `YAKGRID_GEMMA_*`).

**Callers reach it through the gateway, not by address.** An embeddings
request whose need no unit of the gateway's own node meets
(`model: "require:class=embed,dim=512,multilingual=true"`) is forwarded to the
live embed node on the mesh that declares it (`examples/yakgrid-llm/fleet_embed.py`,
chosen from every broker's `/fleet`, nearest probe first). Nothing is admitted:
these nodes serve from their own process. A need no node meets is the usual
`503 nothing satisfies`; a chosen node that is down is a `502` naming it. The
node must DECLARE what callers ask for -- `dim`, `multilingual`, `family`,
`modality` -- because an undeclared attribute is unmet, not assumed.

## The fleet broker — one YakGrid that can see every host

Everything above is per-HOST: a broker arbitrating the model-server processes
that share one machine's cards. The **fleet broker** is the same `hostd` process
with `LIVESTACK_DISPATCH=observe`, pointed at every node on every host. It plans
over the whole fleet and **dispatches nothing**.

Three rules make it safe to add to a running fleet:

1. **One card, one master.** Only the host broker on a machine may warm, evict
   or reclaim on that machine. The fleet broker observes. That covers `reclaim`
   too, which is a write to another process's allocator and is exactly the
   exception that gets forgotten, because "observe-only" reads as being about
   the planner.
2. **Soft state everywhere.** It holds nothing durable. Restart ⇒ refilled from
   the nodes within one probe cycle. Lose it ⇒ today's behaviour exactly. It is
   a single point of *insight*, not of failure.
3. **Consumers degrade to current behaviour when the view is absent or stale.**
   A stale fleet ranking is discarded, not trusted.

`GET /fleet` is the whole-fleet view, grouped by host. One rule shapes it: **an
absence is a row, never a gap.** A peer that cannot be read still appears, with
its state, its age and its last error — a view that omits what it cannot reach
can only report health, which is not what anyone opens it to find out. `load` is
absent when the node reports none, and absent means NO OPINION; a consumer that
reads it as idle steers traffic at the node least able to serve.

Per unit, `/fleet` says `resident` and `busy` — not just how many are resident.
A count cannot answer the question the view exists to answer (what is on this
card *right now*), and anything built on it can only draw a number where the
models should be.

`probe_ms` per node is an EWMA (0.7/0.3) of the wall-clock cost of the snapshot
probe the broker already pays for — the cheapest possible distance signal.
Measured 2026-09-05 from node-a: local nodes ~2 ms, node-b
~13 ms, node-d ~530 ms. Its limitation is stated rather than hidden: it is
distance *from where this broker sits*, so a client in Nanjing must not be ranked
by Vaughan's view of Nanjing. Phase 2's links matrix is what removes that bias.

Live: `livestack-fleetd.service` on **node-a**, port 8801 (8799 is the
local host broker, 8800 is buildd on node-e). It is outside the GFW and
reaches every node directly. Full design and phasing:
`_plans/fleet-broker.md`.

## Connectivity backbone — meshlink, outbound-only

Nodes do not need a reachable IP to join the fleet. A node behind NAT, on a
laptop, or on a network that allows only outbound 443 attaches **outbound** to a
meshlink relay and announces its `mesh://<realm>/<daemon_id>/livestack` name;
brokers and callers dial that name through the tunnel, which terminates on the
node's loopback facade. Nothing dials in. The relay is the meshlink
`mesh_relay` package (one process serves multiple realms); the wire is
meshlink's mux; the route policy is meshlink's Rust core
(`mesh-route-py`); the attachment is meshlink's `mesh_outbound_py` port. The
full integration record is `_plans/meshlink-backbone-plan.md` and the five
decisions in `_plans/meshlink-backbone-decisions.md` (DR-1..DR-5).

**A peer is an opaque URL string in both rosters.** `http(s)://` peers keep
working side by side with `mesh://` peers — `make_peer` is the single
scheme-dispatch point (`http` → RestPeer, `mesh` → MeshPeer, anything else
refused by name), used by seeding, registration and the fleet broker alike.
Membership, planning and pruning never look inside the URL, which is what makes
migration incremental: flip one host at a time, HTTP stays as the permanent
fallback for LAN/VPC peers. A mixed roster (one HTTP peer + one mesh peer in
the same broker) is tested in `tests/test_mixed_roster.py`; the consolidated
no-inbound journey (attach → register → probe → `/fleet/admit` → warm/evict →
relay restart → key rotation → quota refusal) is `tests/test_mesh_e2e.py`.

**Realm isolation is cryptographic.** Livestack runs in its own relay realm
(`livestack`) with its own ed25519 attachment key and its own HMAC cap-key
ring; the caps a caller presents must wear the realm's configured token
cosmetics (`typ`/`aud`) or the relay refuses the door. Benchday's realm on the
same relay process is untouched — a benchday cap presented against the
livestack realm is the cross-realm spoof shape and is refused (tested in
`tests/test_mesh_peer.py`).

**Identity is the operator-assigned `daemon_id`, not the key** (DR-2):
`mesh://livestack/<daemon_id>/livestack` names the node, and rotating either
the daemon's ed25519 key or the caller's cap-key ring changes nothing about
who the fleet thinks this node is. Rotation overlaps on a verify window: the
relay verifies every key in the ring until its tokens pass TTL + grace, so
in-flight tunnels survive a rotation and new mints wear the new key
(`tests/test_relay_rotation.py`).

**Failure semantics over tunnels.** A dial failure that carries a NAMED
degradation — `mesh_tunnel_down` (tunnel dead) or `relay_quota` (the relay's
per-account quota refused the dial with 429, DR-3) — demotes the peer to
`suspect` on the event with a fast re-probe (`LIVESTACK_MESH_SUSPECT_PROBE_S`,
default 10 s), instead of waiting `LIVESTACK_PEER_SUSPECT_SECONDS` of silence.
Placements survive on the remembered read until `mia` at
`LIVESTACK_PEER_MIA_SECONDS` — a relay restart never evicts a GPU placement,
and the row's `degradation` field names which of the two failures it was, so
"transient tunnel-down, re-attaching" and "the relay is refusing us" never
read alike. `relay_quota` is deliberately NOT failed over to another relay:
the quota binds the caller's account, which is the same at every relay. The
relay quota also stacks under Livestack's own `LIVESTACK_ACCOUNT_QUOTA` — the
relay caps streams per realm+account at the door, the fleet broker caps slots
per account at admission.

**Health surface.** A mesh-attached node's `/livestack/health` carries a
`mesh` subsystem: `absent` (not configured — healthy, status `ok`) versus
`degraded` with the attach failure named (relay unreachable, bad config). A
failed attach never boot-blocks: the loopback facade keeps serving and the
supervisor retries on the port's 1 s → 60 s backoff.

## The page — one screen that says where everything is

Everything above is readable only as JSON. `GET /fleet` is complete and nobody
holds five hosts, ten nodes, four cards and their resident sets in their head
from it; the map of what is on which GPU right now got drawn by hand every time
somebody wanted it. **`GET /`** on any broker draws it: a host broker draws the
machine it arbitrates, the fleet broker draws every machine it can see.

One self-contained HTML file (`node-py/livestack_node/ui.html`), no build step
and no CDN — half this fleet is behind the GFW, where a page that fetches a
framework renders blank, and a dashboard that needs a toolchain to change is one
that rots. It polls `/fleet` every 5 s and offers **no lever**: no warm, no
evict, no reclaim. One card, one master — a page that could preempt from a phone
is a second one.

What it draws, and why each choice is the honest one:

- **Machines, then cards, then units.** The machine is the first half of the
  DEVICE id — the hostname the card is in — and deliberately not `host_id`,
  which is a name a node picks for itself: five processes on node-a
  announce five of them (`-b`, `-gpu0`, `-gpu1`, `-bench`) and grouping by it
  draws one machine as five.
- **The bar is the card.** Segments are the resident units at their DECLARED
  footprint — what the planner reserves — and free is what is left of the
  capacity after them. A caret marks where the DRIVER says the used memory ends.
  The two are routinely different (a footprint is a static estimate; a lazy
  backend has not touched half of it), so the measured edge is drawn rather than
  flagged: the first cut raised an amber warning on every card, which is how a
  normal condition becomes an alarm nobody reads.
- **Unattributed is its own block.** Measured used minus what the resident units
  explain — another process on the card, or an allocator pool that was evicted
  and never returned. That is the condition that took a card down on 2026-08-04,
  and this is the only place it is visible at a glance.
- **System RAM per machine**, with the part the YakGrid nodes hold shaded
  separately. A node is not only what it holds on a card, and a machine with no
  card at all (a build host) holds nothing else. A machine whose nodes are too
  old to report it says so — an absent number is never drawn as zero.
- **An absence is a row.** A peer that cannot be read keeps its row with its
  state, its age and its last error; a card no live node reports says "no node
  on this device has been read" instead of showing a 0-byte GPU. When the broker
  itself stops answering the page keeps the last view and ages it in place — a
  blank page cannot be told apart from an empty fleet, and this page is opened
  precisely when something is wrong.

Live: `http://100.64.215.1:8801/` (the fleet broker) and `:8799` on each GPU host.

## Per-account fairness

Two mechanisms, answering different questions. A **ceiling**
(`LIVESTACK_ACCOUNT_QUOTA`) answers *may this account have another slot at all*;
**fair share** (`LIVESTACK_FAIR_SHARE_PENALTY_S`) answers *whose job goes first
when several want the same room*. A fleet with only the first is fair and rigid;
with only the second, one account still takes everything as long as it asks
steadily.

An account at its ceiling gets **429 with the count** — `account quota: acct-a
holds 2 of 2 slot(s); 4 target(s) could otherwise have run asr`. A refusal, not
a demotion: a quiet demotion is indistinguishable from a slow fleet, and the
tenant files a latency bug instead of asking for more quota. Naming the targets
that *were* available is what separates "you are capped" from "the fleet is
full".

Fair share composes with EDF rather than replacing it. A held slot costs 30 s of
urgency, so an account holding four has its jobs sorted as two minutes less
urgent — and a genuinely tight interactive deadline still beats a batch job from
an idle account. On a single-tenant fleet every job carries the same owner, takes
the same penalty, and the order is unchanged.

Usage comes from the broker's own lease ledger, expired entries dropped first: a
quota computed over leases nobody heartbeats would turn one caller's crash into
an outage that outlives it. `GET /fleet` reports the quota **actually in force**
alongside live usage, because a mistyped quota is a safety control that switched
itself off, and that has to be readable rather than inferred.

### Who is asking

**A quota is worth exactly what `owner` is worth**, so `owner` comes from the
credential and never from the request body. `LIVESTACK_FLEET_TOKENS` maps a
bearer token to a principal, and `POST /fleet/admit` requires one:

```json
{"<token>": {"name": "media-corpus", "owner": "media-corpus"},
 "<token>": {"name": "hub", "delegate_prefix": "acct_"}}
```

Two kinds, because two kinds of caller exist. A **fixed** principal is one
service with one identity — media-corpus's ingest is `media-corpus` and can be
nothing else; a body naming anyone else is **403**, not a silent override,
because silent substitution is how a caller ends up debugging the wrong
account's quota. A **delegating** principal has authenticated somebody else and
speaks for them — the hub, admitting work for an account that just signed in. It
may name an owner, but only inside its granted prefix, and that prefix is the
whole reason this is more than a shared secret: without it, one compromised
caller is every account.

Tokens are compared in constant time (a dict lookup answers faster for a wrong
token than a right one, and that difference leaks the token a character at a
time) and never logged — an 8-char SHA-256 fingerprint stands in.

**What it does not do:** it does not authenticate the END user. A delegating
principal asserts "I checked this account" and the broker believes it. That is
the correct trust boundary — the fleet broker cannot verify a benchday login —
but a delegating token is as strong as the service holding it, so issue one only
to a service that authenticates its own callers.

Unset means no auth, which makes any quota advisory; the startup line and
`GET /fleet` both say so rather than leaving it to be discovered.

#### The owner header: `X-YakGrid-Owner`

One header carries the asserted owner from the hub that authenticated a person
through to the fleet broker, so an engine fronted by a hub stops erasing the
app identity at its own door:

    X-YakGrid-Owner: benchday:acct_b

An engine that sees it (yakgrid-llm, polytts, polyasr) admits with that owner
and marks the admission `owner_asserted: true`; a request **without** the
header is admitted as the engine's own identity (`yakgrid-llm:<host>`) and
marked `owner_asserted: false`, because "the engine spent capacity" and "the
engine spent capacity on behalf of an account it was never told about" are
different facts and the ledger keeps them apart.

The header is an **assertion, not a credential**. The engine forwards it to
`/admit` with the engine's own bearer token, and the broker resolves the owner
through the engine's principal — *delegating*, with the prefix the engine was
granted. On this fleet the engines are hub-shared and reachable only on the
mesh, so their prefix is `""` (any owner): they are trusted to relay what a
hub asserted. A public engine gets a narrower prefix. The header is not
`Authorization` because the engines already spend `Authorization` on their own
API keys — overloading it would make an API key and an owner assertion the
same string. It is not a body field because `/v1/chat/completions` is an
OpenAI-shaped body a caller's SDK owns. A header survives every SDK, every
proxy, and the relay.

Read endpoints (`/fleet`, `/fleet/rank`, `/peers`, `/plan`) record the
principal when a valid credential is present and stay open otherwise.

## The decision ledger

Every placement and routing decision writes a record with enough in it to be
second-guessed later, with no live system: what was asked, **the values** each
candidate showed at that instant (with `inputs_at`, so staleness is visible),
what was chosen and why, **why each loser lost**, and — joined later by
`decision_id` — what happened. A record missing the last two is a log line, not
a decision record.

Emitters today: the host broker, on any plan that produced an action (one record
per Evict/Load/Grant/Defer, with the candidate rows the log line never had); and
the fleet broker, on each membership *transition*. Rate is bounded at the
emitter, not by a sampler — a plan with no actions writes nothing, and "still
gone" is not an event.

Storage is bounded before the first record is written (benchday rule 10):
`~/.cache/livestack/decisions-<host>.jsonl` at 32 MiB × 4 and
`fleet-decisions.jsonl` at 64 MiB × 4, enforced by the writer itself.
What falls off the fourth file is gzipped into `archive/` beside it (about 30:1) and kept
`LIVESTACK_LEDGER_ARCHIVE_DAYS` (90; 0 deletes it) within `LIVESTACK_LEDGER_ARCHIVE_MAX_MB` (1024).
Readers and the API do not look there; it is for replay and training. The snapshots below have their
own, shorter bound, so an old archived decision may name one that is gone.
`LIVESTACK_LEDGER_AGE_DAYS` is UNSET by default and unset means the age window is
**disabled** — a delete-shaped bound must never default to deleting on the deploy
that introduces it. `LIVESTACK_LEDGER=0` turns emission off entirely.

Schema: `node-py/livestack_node/decision.schema.json`. Design:
`_plans/decision-ledger.md`.

Plan records also carry `snapshot`: the `sha256:` of the exact `WorldState` and
`PlannerPolicy` that plan was made on, stored once per distinct state under
`~/.cache/livestack/snapshots/decisions-<host>/` (gzip, deduped, 512 MiB cap via
`LIVESTACK_SNAPSHOT_MAX_MB`, plus the ledger's age window). `python -m
livestack_node.replay_plan --since 3600` re-runs every recorded plan from its
snapshot and exits non-zero on any mismatch. Candidate rows name each unit's
footprint and its source (`vllm-startup`, `declared`, `unknown`).

## Proposed: durable workload environments

YakGrid workloads can retain bounded disk state across admitted jobs while
releasing each job's CPU, RAM and execution lease at completion. The caller
uses the existing `POST /v1/workloads/jobs` request with schema 3 and an
`environment` reference (`key` or authority-issued `handle`, with
`reuse: "prefer"`). The authority creates or resolves the logical environment
atomically with job admission; it never grants a worker reservation while the
agent is editing.

Environment support is capability-negotiated. An explicit request must fail
before source upload when the authority or installed handler does not support
it. Authority policy enrolls development and explicitly scoped task-E2E
handlers. Full/coalesced E2E and publishing/release handlers remain on their
existing unified orchestration and refuse environment references. Task-E2E
requires bounded unique exact check IDs; its installed runtime validates them
against captured source and refuses a full-suite selection before preparation.
Its runtime fixtures are recreated for every job.

Workers retain only declared, compatible build and dependency state on a
separate ext4 project-quota filesystem. Each job reconciles the complete
captured source before running in a supervised attempt. It mounts that source
at the host's fixed `task-environment-view` path inside the attempt's isolated
mount namespace, so compiler fingerprints remain stable across attempts and
worker identities on that host. Provisioning owns the empty, private mount
point; a missing or unsafe view disables environment execution. The receipt
records whether the environment was created, reused, rebuilt or relocated. A
parked environment owns disk only. Cleanup must be acknowledged before another
job can write the same handle.

This proposal remains opt-in until authority policy, the Linux quota positive
control, worker profiles, consumer SDK and handler-scope refusals have been
verified together. Operator configuration and commands are in
[`_plans/durable-workloads.md`](_plans/durable-workloads.md).

Committed placements and attempt completion events are written to the bounded
`<state_dir>/workload-decisions.jsonl` ledger (64 MiB per file, four files,
age deletion disabled), joined by decision, job, attempt and environment
generation IDs. An admin can read `GET /v1/workloads/status`; a ledger write
failure appears as `observability_degraded` and does not refuse the workload.

## Fleet roster: `GET /v1/workloads/workers` (read-only)

Any `caller` or `admin` principal can ask the authority for the worker fleet as the
authority itself holds it: `python3 -m livestack_node.workloads.cli --config <caller.json> workers`
(or `WorkloadClient.roster()`). It merges the principals the RUNNING authority has
(`claim_enabled`, host), the `workers` registrations (age, handlers, labels,
capacity/available, host pressure, handler inventory and activation failures) and
running attempts (job id, handler), and gives each worker an `eligible` flag with
`ineligible_reasons`. `disagreements` names: configured but never registered or
silent, registered but not configured, a strict-subset handler list versus a same-host
peer, `*handler_release` label skew between same-host peers, and failed handler
activation. No token or secret leaves the authority. Code: `workloads/roster.py`.

## Compilation policy: review date, warnings and renewal

The authority config key `compilation_policy` names an operator-owned JSON file (on the fleet authority host:
`/etc/livestack/compilation-policy.json`, root-owned, mode 0644). Its shape is fixed (`workloads/compilation_policy.py`):
`{version: 1, revision, expires, hosts: {physical host: [classes]}, enrollments: {enrolled host id: physical host}}`.
`expires` is a Unix time: the date by which the owner reviews the list. Passing it warns and stops nothing. The file
is re-read on every decision and every `worker/report`, so an edit takes effect at once; **never restart the authority
to apply it.**

**What stops work.** Taking a host or class off the list, or a missing, untrusted or invalid file: decisions that need it
are refused at once, including `worker/report` from every worker on an enrolled (non-remote) host if the file is unusable.
Until 2026-12-25 passing `expires` did the same; it stopped every build on 2026-10-31 and on 2026-12-01 (about 9.5 h), so
the owner made it a reminder.

**How it is surfaced (since 2026-12-01).** `CompilationPolicy.status(now)` reports `ok`, `expiring` (within
`EXPIRY_WARN_SECONDS`, 3 days), `expired` (review overdue), or the refusal code of an unreadable file, with the revision and expiry
whenever the file parsed. The roster (`GET /v1/workloads/workers`) carries it as `compilation_policy` and adds a
fleet-level warning (`worker: null`): `compilation_policy_expiring` with `expires_in_s` (negative once
overdue) until it is renewed, or `compilation_policy_unusable` with `refused_workers` when the file cannot be used. The authority remembers each worker's last refused report (in
memory, cleared by its next accepted one), so a refused worker reads `state: refused`, `ineligible_reasons:
["refused_by_policy: <code>"]`, disagreement `refused_by_policy` and, while jobs it serves wait,
`refused_while_work_waits` instead of `silent`. A queued job read back with no placement verdict says
`not placed: no worker has claimed; compilation policy ... is <refusal code>`, and placement's "no fresh worker" reasons carry
the same suffix. Consumers: benchday `scripts/yakgrid-roster.mjs` (WARNINGS) and xc-setup's fleet-drift report, which
pushes it to the owner's phone.

**Who renews it, and how.** The fleet owner (operator) renews it; an agent may renew it only when the owner has asked,
and never changes `hosts` or `enrollments` while doing so. Renewal = a new `revision` and a later `expires`, nothing
else. Keep the old file as a dated backup and replace atomically (same directory, so the rename never exposes a partial
file; the authority refuses symlinks and group/world-writable files):

```
cd /etc/livestack
sudo cp -p compilation-policy.json compilation-policy.json.bak-$(date -u +%Y%m%d)
sudo python3 -I - <<'PY'
import json, os, time
p = '/etc/livestack/compilation-policy.json'
v = json.load(open(p))
v['expires'] = int(time.time() + 365 * 86400)                 # the review period the owner chose (2026-12-25)
v['revision'] = 'benchday-compilation-%s-renew' % time.strftime('%Y%m%d', time.gmtime())
open(p + '.new', 'w').write(json.dumps(v, indent=2) + '\n')
os.chmod(p + '.new', 0o644)
os.replace(p + '.new', p)
PY
```

Verify: the roster's `compilation_policy.state` reads `ok` with the new revision, and refused workers register again
within their retry interval (no restart). Renew when the `compilation_policy_expiring` warning appears.

## Work scopes, causes and blockers (2026-10-08)

A submitter that wants its jobs to die with it names a scope: schema-4 `scope: {key, lease_seconds?}` on `POST /v1/workloads/jobs`
(`WorkloadClient.submit`, then `get_scope(key)`, `renew_scope(key)`, `close_scope(key, reason)`). Closing a scope cancels everything
non-terminal in it and refuses later submissions (`409 scope_closed`). A scope's lease defaults to 30 minutes (5..240); stop renewing
and the authority closes it. `GET /v1/workloads/capabilities` reports `scopes`, `causes` and `deadlines` when the authority has them;
absent means an older authority and the submitter must fall back to per-job cancel and say so.

A job read back carries `cause` once terminal (`kind` from a closed list, `retry` advice, `evidence`) and, while queued unplaced,
`placement.blockers` (`worker`, `host`, closed `code`, `detail`). Opt-in per submission: `max_queue_seconds`, `progress_deadline_seconds`.
Reference: `_plans/durable-workloads.md` ("work scopes, typed causes and structured blockers"); code `workloads/causes.py`,
`workloads/store.py` (`close_scope`, `_job_verdict`), `workloads/placement.py` (`_wait`).

### Attempt progress (contract v1; openspec `attempt-progress-reporting` in the benchday repo)

A handler writes `$YAKGRID_OUTPUT/progress.json` (Python `lease_helper.report_progress`, Node
`workloads/lease_helper.mjs` `reportProgress`; `supervised/` wraps both, see its `SPEC.md`):
`{phase, done?, total?, unit?, fraction?, message?, beat?}` (`message` one line <= 200 bytes, `detail` is the legacy alias,
`beat` a liveness counter). The authority stamps every time itself. A job read carries:

- `progress`: the document plus `reported_at`, `changed_at`, `phase_started_at` (authority clock) and `dropped`
  (reports coalesced by the per-attempt token bucket). Absent until the first report.
- `attempt`: `started_at`, `worker`, `handler`, `fence`, and `activity_at`, the worker-owned liveness: the authority time of
  the last heartbeat that saw the attempt's `*.log` files grow (no text, no sizes). Independent of the handler.
- `progress_verdict` (running jobs with a silence limit): `{state: ok|overdue, mode: report|enforce, source: spec|contract,
  limit_seconds, quiet_seconds, activity_quiet_seconds?}`. Read-side only; in `enforce` the same limit fails the job
  (`stalled_no_progress`).

Authority config `attempt_progress` (restart-only): `strict_contract` (a handler release with no `progress_contract` is
refused to stage; off by default and the registry logs the ones that lack it), `deadline_mode` (what a submitted
`progress_deadline_seconds` does; `enforce` today's behaviour), `handlers.<id>` (contract and `deadline_mode`, overriding the
release manifest's `progress_contract`). A limit derived from a contract's `max_silence_seconds` only reports unless the handler is
flipped to `enforce`. Token bucket per attempt: `max_per_period` (default 12 per 60 s); reports over budget are held (latest wins)
and published when a token returns. Conformance: `tools/check-supervised-handlers.py` (ratchet allowlist).

## Live workload handler releases (initial E2E rollout shipped 2026-10-04)

The durable workload authority and worker remain responsible for admission,
placement, leases, fencing, supervision, and cleanup. Product handler code moves
as an immutable package with a canonical release digest. An operator stages and
activates a compatible package through the running authority; workers receive
the desired generation on their existing registration and report loop, verify
the package, then atomically switch their local registry pointer. This does not
restart the authority or worker, and an active attempt keeps the exact handler
descriptor it started with.

Job acceptance resolves a default to one release digest and stores that choice
with the job. Queued jobs, retries, results, and artifact handling keep that
digest when a newer release becomes the default. A compatible code update for
an already authorized handler is therefore plug-and-play. Adding a logical
handler ID, runtime, backend, or new execution contract still requires an
operator-controlled core/configuration rollout; package metadata cannot grant
signing, compilation, host, or network privileges.

The operator entry point is `python -m
livestack_node.workloads.handler_release_cli --config <private-config>`. Its
commands are `status`, `stage --bundle <bundle-dir> --handler <id>`,
`activate --handler <id> --digest <release-digest> --expected-generation <n>`,
and `rollback` with the same compare-and-swap arguments. Activation receipts
show the committed generation; status reports defaults, worker-effective
generations, installed digests, and recent refusals. Rollback selects a retained
digest in a new generation and affects future acceptance only.

The bundle `stage` reads is produced by the application-neutral builder `python
-m livestack_node.workloads.handler_package_builder --root <files> --out
<bundle-dir> --spec <spec.json>` (or `build_bundle()` from Python). The spec names
`release_version`, `platform`, `architecture` and, per handler id, `runtime_id`
(must be in the operator-installed set, default `node22`/`python3`), `entrypoint`,
`arguments`, `outputs`, `infrastructure_exit_codes` and the payload/result schema
ids. It refuses links, special files, an unknown runtime, an entry point outside
the package and an output directory inside the package root, and its digests are
byte-identical to the shared v1 fixture.

The initial bounds are 64 handler IDs, four releases per handler, 2 GiB per
package, 16 GiB of authority package bytes, 4 MiB of manifest metadata, 16
staged candidates, 16 activation receipts, 256 installed worker packages, 260
worker package-root entries (at most three transient entries), and 16 GiB of
worker package bytes. Collection requires complete reference evidence
and at least 24 hours of unreferenced age; an unset window preserves files and
reports the refusal. The paired Livestack and Benchday implementation is
landed. The initial live policy covers only the full and dependency E2E
handlers on three Linux/x86_64 workers; build/release handlers remain explicitly
on their legacy path until their target-specific migration. Current defaults,
worker inventories, paired revisions, and rollback evidence are recorded in
[`_plans/durable-workloads.md`](_plans/durable-workloads.md).

## Unit composition — what a card SHOULD run, proposed, never applied

The planner loads and evicts the units it is given. **Composition** decides what a
unit is: its base model, LoRA adapters, KV dtype, context length and batch cap.
Openspec change `yakgrid-placement-foundation`. Three inputs, then one decider.

**Measured cost.** yakgrid-llm pipes each vLLM's output through
`livestack_node/vllm_startup.py` (the journal still gets every line), and after
ready it reports the engine's own numbers on `/residence` as `measured`, beside the
declared `footprint`. Those numbers are weights + non-torch, peak activation, KV bytes
and tokens, and CUDA graphs, which sit outside the `--gpu-memory-utilization`
budget. `measured.min_footprint` is the least it can run with: weights, activation,
graphs, and KV for one full-length request, since the rest of the KV pool is elastic.
**The broker adopts the measurement.** Residence charges `measured.footprint`,
admission needs `measured.min_footprint`, and the unit is labelled
`footprint_source: vllm-startup`. The device reserve (`LIVESTACK_RESERVED_GB`)
covers activation that declared footprints leave out, so it is charged only while
some unit on the device, or the one being placed, is declared. Charging it on top of
a measured footprint once made the 27B unplaceable on its own card (design §8b–§8c
of the openspec change). A
report that does not parse is `measured: unknown`. Measurements persist per composition hash in
`~/.cache/livestack/unit-costs.jsonl` (256 rows).

**Demand log.** One JSONL record per request the node itself serves or refuses:
`ts, unit, composition_hash, adapter, route (classifier|chat/completions|…),
owner_ns, principal, requirement_hash, prompt_tokens, completion_tokens, n,
elapsed_ms, queue_ms (null: not measurable yet), outcome, http_status`.
- **No token count is ever a 0 placeholder.** Tokens are read from the tail of the
  response. A stream without `usage` records `null`.
- **No person's id.** `owner_ns` is the namespace only (`benchday:`). An
  unprefixed owner gives `null`.
- **Location:** `~/.cache/livestack/demand/<host_id>.jsonl`, 64 MiB × 8.
- **Age window:** `YAKGRID_DEMAND_LOG_AGE_DAYS`, intended value **21**. **Unset
  disables the log** and `/residence` says why.
- **Drops are counted.** Writes go through a bounded queue off the request path;
  a full queue drops the record and counts it in `demand_log.dropped`.

**Facts.** `GET :8188/composition/facts?since=<epoch>` (read-only) returns:
- the live units as launched, each unit's `lora_base`, and every measured row;
- `adapter_catalogue`: every directory in `YAKGRID_ADAPTER_DIR` (default
  `/var/lib/yakgrid/adapters`) with its rank and trained base; an unreadable one is
  listed with its error;
- `kv_dtypes` from `YAKGRID_KV_DTYPES` (default `auto`). This is an engine fact
  recorded as data: fp8 on node-a needs the gcc-14 drop-in below;
- the demand trace.

A unit's `lora_base` is the unquantized model it quantizes (for `llm_general`,
`Qwen/Qwen3.8-27B`). An adapter on disk is a candidate for a unit only when its
`base_model_name_or_path` matches that unit's `lora_base`.

**Propose.** `python -m livestack_node.compose` (from `node-py/`) fetches the facts
(`LIVESTACK_COMPOSITION_FACTS`, default `http://127.0.0.1:8188/composition/facts`) and
enumerates every composition the search allows. For each candidate:
- `feasible()` checks the hard limits in code: memory budget, CUDA graphs outside
  it, KV tokens ≥ `max_model_len`, adapter base and rank, KV dtype on this engine,
  no truncation of the trace, HARD_PIN;
- `cost()` scores it by replaying the trace through a KV-pool/batch/adapter-slot
  admission model, with weights from `composition_weights/v1.json` in
  request-seconds.

It keeps the live composition unless a candidate beats it by more than the change
cost (restart downtime × rate × unserved, plus 600 per never-started flag). The
output is one ledger decision in `~/.cache/livestack/composition-<host>.jsonl`
(`emitter: composition`, `decision: compose`, every candidate with its prediction and
cost in `detail`, the facts stored as its `snapshot`), plus the proposal as a diff of
the units file. Other modes:
- `--no-record` prints without writing;
- `--replay <decision_id>` re-runs a decision from its snapshot;
- `--outcomes` joins what happened to past proposals, each exactly once: the first
  measurement of the chosen composition (predicted vs measured per term), hourly
  served counts for 24 h, and `not_applied` after 7 days.
  On node-a, `livestack-compose-outcomes.timer` runs this hourly (unit
  files in `node-py/examples/yakgrid-llm/systemd/`). Check it with
  `systemctl list-timers livestack-compose-outcomes.timer` and
  `journalctl -u livestack-compose-outcomes`. A failed run leaves the service
  `failed`.

**Applying a proposal is a person's action**, gated in this order:
1. Back up the units file.
2. Apply the diff.
3. Restart `yakgrid-llm`. `llm_general` measured 125–145 s down.
4. Check that the engine is ready.
5. Check that `/residence` `measured` is within the prediction's margin.
6. Check that `kv_tokens` ≥ `max_model_len`.
7. Check that the first demand records are `ok`.
8. If any check fails, restore the backup.

**Validating the queueing model:** `python -m livestack_node.replay_validate --hours 24`
compares the replay with vLLM's own stats lines per engine lifetime. The model counts
KV in pages (block from vLLM's startup line, per-sequence state fitted with
`--fit-state`), runs `n` samples as `n` sequences, and serves prompts through one
shared prefill server. On 2026-09-30 it matched the engine's mean running (2.04 vs
2.13) and KV usage (0.263 vs 0.265). Each cost says which accounting priced it
(`kv_accounting`), and a paged base with an unmeasured block size is unknown. See
`_plans/composition-replay-validation.md`.
To measure a composition's pages per sequence directly, at a quiet moment:
`python scripts/measure_kv_pages.py <kv_tokens> <block_size>` (from `node-py/`).
State pages differ by KV dtype (2026-10-01: fp8 1.94, bf16 2.22 on the 27B), and
fitted values on a measured row survive yakgrid-llm restarts.

Known limits of v1 (design §8a, §6):
- Only two measured rows exist today, so per-adapter deltas assume KV dtype does not
  move weights or activation.
- The admission model under-predicts queueing below a full KV cache (the journal
  shows waiting at 80–90%).
- It proposes one device's change at a time.

**fp8 KV on node-a needs gcc-14.** FlashInfer JIT-compiles its fp8
prefill kernel at startup, and CUDA 12.9's nvcc refuses the system gcc-15.
`/etc/systemd/system/yakgrid-llm.service.d/40-nvcc-gcc14.conf` sets
`NVCC_PREPEND_FLAGS=-ccbin /usr/bin/g++-14`. Without it the unit crash-loops, as it
did for about 5 minutes on 2026-09-28.

### The JEMM template for `/v1/classifier` (opt-in)

`POST /v1/classifier` compiles a choice question into a one-token decision on the
base model (Simple Jev v1). With `"options": {"template": "jemm"}` it uses
`livestack_node/decisions/jemm.py` instead:
- **Prompt:** JEMM's own prompt, as its model card specifies it.
- **Model:** the `jemm` LoRA adapter (a `require:` model gains `,adapter=jemm`).
- **Scoring:** the temperature in `decisions/jemm_calibration.json`. The response
  reports `template_version: jemm-v1`, the calibration id, and a per-answer
  `undecided` flag (top probability below the card's threshold). The flag is
  reported, never acted on.

Limits and status:
- Choice questions and `state` only; anything else is refused by name.
- Up to 20 candidates (vLLM's `top_logprobs` ceiling), not the card's 32.
- The card's temperature was fitted on the bf16 base. It was checked against the
  int4 base on the 98-row held-out pane-status set with
  `scripts/fit_jemm_calibration.py`. A refit did not clearly beat it (NLL 0.2248 vs
  0.2281, worse ECE), so the card's value stands, recorded with that report.
- On that set JEMM scores about 0.91 binary accuracy against about 0.85 for Simple
  Jev. That is about six rows of difference, which is not qualification.
- **Nothing in production sends `template: jemm` yet.** The benchday hub still uses
  Simple Jev v1.

## Engine units — a non-vLLM engine on a card (Strata / flash_next)

An **engine unit** runs a model through an engine that is not `vllm serve`:
one that keeps its weights in host RAM and sizes its own cache to the VRAM it
finds. The first one is **Strata** (`Niko1221/Strata`, llama.cpp lineage)
serving **Qwen3.8-Flash-Next** — on node-a card 1, and since
2026-10-18 on node-g's one card. A Strata unit is DECLARED BY WHAT IT NEEDS,
like any other unit — no whole-device claim:

| Declaration | Where | What it buys |
|---|---|---|
| `"engine": "strata"` | units file | the adapter that drives it (`examples/yakgrid-llm/engines/strata.py`); never a requestable attribute |
| `"footprint_gb": 21` | units file | the VRAM it holds. The adapter launches the engine with `--vram-reserve-mib` = free VRAM − min(grant, footprint), cache on `auto`, so the engine holds what it is charged (measured on node-g: 21.17 GiB for 21 declared) |
| `"ram_gb": 45` | units file | the host-RAM claim, planned against the HOST pool (one pool behind every card) — planning only its VRAM is how a host swaps. Measured on node-g (0.1.45, Q2_0, 2 slots, 128K): 38.4 GiB resident = peak, 33.1 anonymous + ~5.2 shared, 0 locked |
| `"attributes": {"max_concurrent": 2}` | units file | the engine's batch slots: the Strata adapter writes it as `"parallel"` into the sized config, overriding setup's value, so YakGrid's admission and the engine's slots cannot disagree; YakGrid's unit queue holds the rest |

`exclusive_device` still exists in the planner for a unit that truly takes a
whole card, but a Strata unit no longer needs it: it is planned by its size, so
the planner evicts the card's other tenants because the space is needed (on
node-g: polyasr and polytts, both UNPINNED), not because a flag said so.

**Launch.** The adapter runs the repo's own server, byte-for-byte what
`run-<model>.sh` runs: `<root>/.venv/bin/python <root>/serve/server.py --engine
strata --config <sized copy> --port N --host 127.0.0.1` + `extra_args`. The
engine command line lives INSIDE the config (setup writes it), so the adapter
writes a sized sibling, `yakgrid-<unit>.strata.json`, with `--expert-cache auto
--vram-reserve-mib R` replacing setup's. Auto, not an explicit `--expert-cache
N`: auto re-checks its fit once the slots are written, an explicit size does
not, and Strata measured a cache at 0 MiB free decoding 7x slower. Pin the
engine to ONE card with `--gpu <nvidia-smi index>` in `extra_args` (the setup's
default is BOTH cards split), or the planner's one-card claim is a lie.

**Measure.** The VRAM and RAM are held by the ENGINE, a child of the serve
server; `measure()` reads the whole process family (NVML per pid, /proc). It
read the server's pid alone — and was handed `None` — so the footprint was
`unknown`, which the planner charges as the whole device: a whole-card claim by
accident.

**The rev is pinned**, in `<root>/STRATA_VERSION` (what `engine_rev` reports to
the ledger record of every load).

**Since Strata 0.2.17 (2026-11-21) the serve tree is `<checkout>/terminal`**
(upstream moved `serve/` there; `strata_root` names that directory, so
`<root>/serve/server.py` and `<root>/.venv` still hold) and the engine is
upstream's signed prebuilt `strata-engine-<ver>-linux-x86_64-cuda-cuda12`
tarball, unpacked to `~/strata/releases/<ver>` and named by the run config's
`exe`/`lib_dirs`. Nothing is built on the node. The checkout is
`zigzag-tech/Strata` `zz/v<ver>`: the upstream tag plus vLLM's
`continue_final_message`, which Simple Jev needs (stock Strata ignores it, so
the primed `{"answer": "` vanishes). Logprobs, also under `"parallel"`, are
upstream. `strata_hidden` is NOT carried: it needs an engine change and no
prebuilt engine since 0.1.56 has it, so a request that names a label head
(`options.head`) fails with `HeadError` ("the served model returned no hidden
state") until it is upstreamed. Upgrade = clone the branch, unpack and sha256-check the tarball
against the release's `SHA256SUMS.txt`, build `terminal/.venv` from
`terminal/requirements.txt`, rewrite the run config's paths, repoint the unit
(`strata_root`, `strata_config`, `engine_source.rev`), restart `yakgrid-llm`.
The old `~/strata/strata-jev` stays for rollback (restore the units-file backup).
Record of the 0.1.56 -> 0.2.17 move: xc-setup `docs/decision-model-yakgrid.md`.

The source-build runbook (pre-0.2.17, `~/strata/strata`):

```sh
diskreap auto --force          # the install wants ~70 GB of disk; stop below 100 GB free
cd ~/strata/strata && git checkout <rev> && echo <rev> > STRATA_VERSION
NVCC_PREPEND_FLAGS="-ccbin /usr/bin/g++-14" CUDAHOSTCXX=/usr/bin/g++-14 \
  ./setup.sh --yes --family qwen --model Q2_0 --context 131072 --vision gpu \
             --no-start --port 8191
./strata.sh verify             # the API shape: tool_calls, usage, stream usage
```

**Images are a setup choice, not a units-file one.** Flash-Next reads
pictures through a separate 0.9 GB encoder that setup installs only when
asked (`--vision gpu`; `--yes` alone leaves it OUT). The adapter publishes
`vision` from the run config (a `"vision"` section whose encoder files exist),
so a host set up text-only says `vision: false` truthfully and a units-file
`"vision": true` cannot paper over it. The GPU encoder is held inside the
unit's VRAM footprint (it starts before the engine, whose auto expert cache
then sizes to what is left), so text decodes a few % slower (Strata
DETAILS.md, "Images").

The gcc-14 drop-in is this host's (`YAKGRID.md` fp8 note above): CUDA 12.9's
nvcc cannot identify itself under gcc 15. `--no-start` because YakGrid owns the
lifecycle — the unit starts the engine through its adapter and kills it on
eviction (process death is the only thing that returns the memory).

**Floors** (the honest cost, stated once): while Flash-Next is resident, any
request for `llm_general` waits for Flash-Next's `min_residency_s` to lapse, its
idle eviction, and the 27B's ~50 s reload. Declare `min_residency_s` on the
unit (measured reload + margin), keep `llm_general` the `default: true` unit
(so `model: "local"` keeps reaching the 27B), and let the queue make the wait
visible (`queue_ms` on every demand record). A broad long-context request
(`require:class=llm,context_len>=N`) is what loads Flash-Next — requests are
the only lever, and `POST /model/warm` never bypasses admission.

**Never set `YAKGRID_LLM_COLOAD=0` on a multi-unit node.** `coload=0` means
acquiring ONE unit evicts the others in the process — right while a node served
one model, and a trap the moment a node declares several for one card. It was
set here from the single-model era and, during the acceptance, every concurrent
named request `ensure()`d its unit and stopped the just-loaded Flash-Next
mid-request. A multi-unit node coloads by default and the PLANNER decides what
goes; the override lives disabled as
`/etc/systemd/system/yakgrid-llm.service.d/80-coload.conf.disabled-20261002`.

Design record + what this does NOT fix: `_plans/yakgrid-engine-units.md`.

## Speed as evidence — a caller states how fast, the fleet answers where (2026-10-18)

A caller says how fast it needs an answer, never which host:

```jsonc
{"model": "require:class=llm,context_len>=131072",
 "yakgrid_prefer": [{"metric": "llm.decode_tok_s", "direction": "max"}], ...}
```

**Measured, per unit, per host.** Every response the yakgrid-llm proxy relays
is timed (`livestack_node.demand_log.UsageTail.speed`): the engine's own
`timings.predicted_per_second` when it reports one (Strata does), else a stream
timed from its first text to its last chunk; a body that arrived all at once
gets no rate. First token is measured from when the request reached the engine,
so a queue wait is not the engine's latency. `SpeedStats` keeps SOLO and
BATCHED samples apart — a batched engine decodes each stream slower, and
averaging the two describes neither — and publishes medians with real sample
counts. Each demand record carries `decode_tok_s`, `first_token_ms`,
`speed_source`, `in_flight`; a restart re-reads them, so evidence survives.

**Published per unit.** The node's capability `inventory` is
`{"units": {<unit>: <prefer inventory>}, "host": <hardware>}`; the fleet
broker carries it verbatim. `fleet_rank` reads the evidence of the best unit
that satisfies the requirement (`_unit_evidence`), not one number per node — a
node with a fast 27B and a slow 125B has no single decode rate. `host` (CPU,
RAM, GPU, driver) explains a difference; it is never a ranking input.

**Warmth meets the requirement.** `warm_for(node, kind, require)`: a resident
unit that cannot serve the request does not make its node warm for it. Before
this, node-a's resident 27B (24K window) made the tower "warm" for a
131K request, so warm-first would have sent it there to evict the 27B while an
idle host could load the right unit.

**Routed across hosts.** A request whose `prefer` names `llm.decode_tok_s` or
`llm.first_token_ms` is ranked over the fleet broker's `/fleet` view and
forwarded to the winner, body as asked, `x-yakgrid-routed` set (the receiver
serves; it never re-routes). A request with no speed preference also travels
when nothing resident and unsaturated here can serve it — see "Regional
routing" below. Fleet broker: `YAKGRID_LLM_FLEET_URL`, else the last of two
`LIVESTACK_BROKER_URL` entries.

**A collapsed unit is not a ready one (2026-12-23).** A resident unit with a free slot
used to keep every ordinary request, whatever its speed. On xc-tower-ubuntu a 35B model that
is partly in host RAM fell to 1.6 tok/s beside agent builds and held 25-minute answers while
zz-leaky did 67 tok/s. Now, when the MEASURED decode rate is under 10 tok/s
(`fleet_rank.SLOW_DECODE_TOK_S`) and the answer would take over 5 s, the request is ranked by
finish time (trigger `slow`) and stays only if nothing finishes sooner. A unit never measured
is not slow. If the collapsed unit is all there is and a unit measured fast is only
momentarily unavailable (`fast_but_unavailable` in the route record: no room, leased, cold),
`yakgrid_urgency: background` work waits for it, at most half its own wait allowance and
`YAKGRID_LLM_SLOW_WAIT_S` (180), and the wait is charged to that allowance; other work is
served at once. The collapse is a named fault: `slow_units` in `GET /health`, and a
`FAULT slow_unit` journal line at most every 10 minutes per unit.

**Cold against warm, priced by finish time.** Warm-first alone sent a speed
request to a slow host that kept its model over a fast host that had unloaded
it, however long the answer. For a speed preference `fleet_rank.rank` now
prices every target as `load (cold only) + first token + tokens / decode`
(`finish_estimate`), tokens being the request's `max_completion_tokens` /
`max_tokens`, else 512 (`fleet_route.DEFAULT_EXPECTED_TOKENS`). For `/v1/classifier`, one next token per
question is charged to placement and the router's outstanding sends. A cold target
that finishes sooner than EVERY warm one joins them, and once one is in the
running the order is the finish time. Load times are MEASURED: each engine
start to serving is appended to `~/.cache/livestack/unit-loads.jsonl`
(`demand_log.LoadTimes`, env `YAKGRID_UNIT_LOADS_FILE`) and published as
`llm.load_s` (median of the last 10); the unit's declared `reload_cost` is the
prior, marked `declared`. Silence keeps warm-first: a cold target with no
load or decode figure, or any warm target with no decode figure, is not
priced at all. Every held-back cold row says why (`finish≈14.6s with its 12.0s
load, not sooner than warm 7.3s`). Worked numbers: a 4,096-token answer is
~47 s on a cold node_g (12 s load, 116 tok/s) against ~100 s on a warm tower
(41 tok/s), so it goes to node_g; a 300-token answer is 14.6 s against 7.3 s,
so it stays on the tower. The estimate includes measured queue wait. It covers
one answer and leaves the cost to other users of any displacement unpriced.

**Single-question classifications on shared cards.** An eight-second cold
start assumes the new model can start loading. Free memory, readiness and
residency come from different samples. If one different resident on that
device plus the smallest compatible load exceeds the card's capacity, the
placement receipt names the competing resident and leaves the finish time
unpriced. A warm option keeps precedence. When all candidates are cold, a
worker with measured free room and no such conflict comes first. A sole
candidate can still ask its host broker for admission. The rule changes no
queue limit or attempt count. Missing sizes give no evidence of conflict.

**Dry run.** `POST /yakgrid/route` on any yakgrid-llm node takes the chat body
you would send and returns the resolved requirement, this node's units with
their receipts and measured speed, and the fleet ranking with every
candidate's reason — loading and forwarding nothing.

```sh
curl -s -X POST http://100.64.239.1:8188/yakgrid/route -H content-type:application/json \
  -d '{"model":"require:class=llm,context_len>=131072",
       "yakgrid_prefer":[{"metric":"llm.decode_tok_s","direction":"max"}],"messages":[]}'
```

**Measured on the pilot** (node-g: Ryzen 7 9800X3D, DDR5, RTX 3090,
Strata 0.1.45 Q2_0, 2 slots; engine-reported decode, 300-token answers):

| concurrent | per-request decode | aggregate | first token |
|---|---|---|---|
| 1 | 100–135 tok/s | 111–117 | 0.17 s (2 s on a cold first request) |
| 2 | 64–67 tok/s each | 121–123 | 0.18–0.41 s |
| 3 | two at ~64, the third queued (`max_concurrent: 2`) then ~120 | 106–119 | 3rd: ~5 s in YakGrid's queue |

Two slots buy ~+8% aggregate over one: batching here is for not making the
second caller WAIT, not for throughput.

node-a's Flash-Next (i5-9400, older Strata e416ba57) logged a median
41 tok/s solo decode over 14 requests (max 64) — about 2.5x slower, with two
confounds stated: a different Strata version and longer prompts (~2.8K). This
is the difference the ranking now sees as evidence rather than a declaration.

**The event loop must stay free while admission waits.** `admit()`, the
same-host holder lookup and the fleet fetch are blocking HTTP and ran ON the
node's loop; the broker planning an admission probes this node's
`/livestack/residence`, which could not answer, so each admission cost a 5.0 s
probe timeout during which every stream the node relayed stopped being read
and its engine stopped decoding (node-g: a 3-way burst lost ~5 s on its two
running requests, 12.4 s → 7.6 s once fixed). They run on a worker thread now
(`_off_loop`); `tests/test_yakgrid_llm_loop_blocking.py` reproduces it.

**A floor: `decode_tok_s>=20` (2026-12-28).** A caller that has no use for a slow answer
says so in its requirement, in either spelling:

```jsonc
{"model": "require:class=llm,aa_index>=20,decode_tok_s>=20", ...}
{"yakgrid_requires": {"class": "llm", "decode_tok_s>=": 20}, ...}
```

A unit measured below it is filtered (`filtered: too slow (decode_tok_s>=20: measured 4.1
tok/s)`), warm or cold; when none is left the request is refused with that reason, not
served slowly. Only `>=` and `>` are accepted. It is a MEASURED clause
(`requirements.MEASURED`): no unit declares it, so the planner is never sent it
(`declared_only`) and `fleet_rank.below_floor` decides. The figure is the unit's recent rate
(below), else its solo rate. **No evidence from the last 10 minutes rejects nobody**: a
rejected unit gets no traffic, so without that rule one slow spell would shut it out until its
evidence aged out a day later. The first request after the silence re-measures it. A unit with
no evidence of its own is held to that of a unit of the same model on the same node, so a floor
never loads the long-context copy of a model just measured too slow. A node asks its planner
for a unit that meets the floor by name, since the planner knows only what units declare.
`YAKGRID_ROUTER_MIN_DECODE_TOK_S` is the router's floor for requests that state none
(0, the default, is off; `yakgrid_urgency: background` is exempt; a caller opts out with
`decode_tok_s>=0`).

**What a unit does NOW (2026-12-28).** Beside the solo median, a unit publishes the median of
its last 10 minutes, batched or not: `llm.decode_recent_tok_s` and `llm.first_token_recent_ms`.
Finish estimates, the collapsed-unit rule and the router's own-send prices read it once it has 3
samples, and fall back to solo. Prompt reading counts for answers that are not streamed too
(the engine's `timings.prompt_ms`). A single classification is priced by its measured service time,
no longer capped at 5 s for the router (the queue's own forecast keeps that cap). Why: zz-leaky
published a solo 17-22 tok/s while live requests decoded at 2-10, won 24% of the Tokyo router's
LLM rounds, and half of what it took was refused or abandoned.

**Not done yet** (honest list): cold-start priors from
hardware for a unit with no samples yet; the scheduler (`choose_target`)
weighing throughput. (The host-RAM ledger the first version of this list named
is the next section.)

## Placement as a problem — a pluggable ranker behind `placement/v1` (2026-11-04)

openspec `yakgrid-speech-routing`. "Which candidate serves this request" is stated
as DATA and answered by a pure function, so a smarter ranker (learned, neural,
LLM-based, a world model) can be registered and selected by config later. None is
built: one deterministic ranker, `default-v1`, answers every kind today.

```
problem  = {schema:"placement/v1", problem_id, ts, kind, request{}, context{},
            candidates:[{id, facts{}, eligible, ineligible_reason?}]}
ranking  = {ranking:[{id, score, explain{}}], attempt_policy?{max_attempts,
            per_attempt_timeout_s, retry_after{min_s,max_s}}}
decision = {problem_id, ranker, ranking, chosen, attempt_policy, fallback, shadow}
Ranker   = Callable[[problem], ranking]            # pure; register("name@ver", fn, accepts=("placement/v1",))
```

Code: `livestack_node/placement.py` (types, registry, `run`, log, replay),
`placement_default.py` (the fleet problem builder and `default-v1`, an adapter over
`fleet_rank.rank`, which is unchanged and is the regression baseline), wired in
`examples/yakgrid-llm/fleet_route.choose` so the router, and every caller of
`choose`, goes through it. `kind` selects which facts apply (`polyasr`, `polytts`,
`llm`, `embed`; a workload-to-worker placement is just another `kind`).

- **Hard constraints are not the ranker's.** Eligibility (serves the kind/voice/model,
  region policy, ready, not leased: `device_busy`, fresh, not held back) is stamped on
  each candidate BEFORE ranking with the rule that decided it. A ranker orders and
  scores only the eligible; a ranking naming an ineligible, unknown or repeated id is
  illegal and is replaced by `default-v1`.
- **A ranker has a hard budget** (`YAKGRID_PLACEMENT_BUDGET_S`, default 0.25 s).
  Exception, timeout, schema it does not accept, unregistered name, malformed or
  illegal output -> `default-v1`, with `decision.fallback = {from, why}` and the same
  in the log. A ranker may propose an `attempt_policy`; bounds are ours
  (1..5 attempts, `Retry-After` clamped 1..300 s).
- **Forward compatible.** Rankers ignore unknown fields/facts/context; the log keeps
  them. Add context under a namespaced key (`net.rtt_ms`, `acct.prefs`); a ranker
  states the schemas it accepts, and a problem of another version goes to the default.
- **Config, not code.** `YAKGRID_PLACEMENT_RANKERS='{"polyasr":"my-ranker@1","*":"default-v1"}'`
  selects per kind; `YAKGRID_PLACEMENT_SHADOW='{"polyasr":"candidate@2"}'` runs a
  second ranker on the same problem, logs both rankings, and never acts on it.
- **Learning-ready log, no learning.** Every decision (`event:"decision"`: the
  problem as the ranker saw it, ranker@version, ranking, shadow, chosen, fallback)
  and its outcome (`event:"outcome"`: success, cause, first_byte/first_partial/final
  ms, attempts; unknown is null) go to the placement log, a `demand_log.DemandLog`.
  **Bound and enforcer:** size x files rotation + an age window
  (`YAKGRID_DEMAND_LOG_MAX_MB`, `_FILES`, `_AGE_DAYS`; unset age disables the log, it
  never means keep forever), enforced by `JsonlLedger`; each record is capped at 64 KiB
  (`problem_truncated`); writes are off the request path and drops are counted.
  `placement.replay(records, ranker)` is the offline interface: it feeds logged
  problems to a ranker and reports whether it put the target that actually succeeded
  first. Counterfactual evaluation is deliberately not built.

**Worked example 1 — a new context feature.** Measured RTT per client region:
the problem builder adds `context["net.rtt_ms"] = {target_id: ms}`. `default-v1`
ignores it (and the log keeps it); a ranker that wants it reads
`problem["context"].get("net.rtt_ms")`. Nothing else changes.

**Worked example 2 — a new ranker.**

```python
from livestack_node import placement
def by_rtt(problem):
    rtt = problem["context"].get("net.rtt_ms") or {}
    order = sorted(placement.eligible_ids(problem), key=lambda i: rtt.get(i, 1e9))
    return {"ranking": [{"id": i, "score": -rtt.get(i, 1e9), "explain": {"net.rtt_ms": rtt.get(i)}} for i in order]}
placement.register("rtt@1", by_rtt)      # then YAKGRID_PLACEMENT_SHADOW first, RANKERS once replay agrees
```

Tests: `node-py/tests/test_placement.py` (default-v1 == fleet_rank order; unknown
context ignored and logged; each misbehaviour -> default-v1 with a logged reason;
shadow never acts; replay).

## Speech router on the China relay host (node-e) — runbook (2026-11-04)

openspec `yakgrid-speech-routing`. The router places speech for relayed phones: phone
-> node-e-cn relay -> router (loopback) -> best engine. The hub is control plane
only (tokens + route hints); no audio or transcript is stored by it or by the router.

- **Unit** `yakgrid-speech-router.service` (systemd USER unit, `ubuntu`, linger on),
  `NoNewPrivileges`, `PrivateTmp`, `ProtectSystem=strict`, writes only its log dir.
  Listens **127.0.0.1:8189** (8188 is the existing LLM router, unchanged). Release dirs
  `~/.local/share/yakgrid-speech-router/releases/<sha>` (a `git archive` of
  `node-py/livestack_node` + `examples/yakgrid-llm`), `current` symlink, own venv (adds
  `websockets`). Env `~/.config/yakgrid-speech-router/env`; holds no credential.
- **Bind.** `YAKGRID_ROUTER_HOST` is one address or a comma list (`127.0.0.1,100.64.202.1`): the second address lets a relay on another tailnet host (node-k) use this router as its `yakgrid-asr` target. Name addresses; never `0.0.0.0`.
- **Fleet view** from `http://100.64.215.1:8801` (the tower's fleetd), because the
  cn fleetd (then on node-e) listed only 3 peers and no polyasr node. A refresher thread
  (`YAKGRID_ROUTER_VIEW_REFRESH_S=5`) keeps it fresh off the request path (the fetch
  takes 1-6 s over the mesh); a dead broker keeps the last view for `STALE_MAX_S` (300 s).
- **Relay target** `yakgrid-asr=http://127.0.0.1:8189` appended to `speechRelayAsrTargets`
  in `/etc/benchday/relay/regional-relay-node-e-cn.json` (additive: no other target
  changed). The relay reads it at start only, so applying restarts
  `benchday-regional-relay` once. `/health` is speech-aware
  (`YAKGRID_ROUTER_HEALTH_KIND=polyasr`: 503 + reason when no engine can serve), so the
  relay's probe does not advertise a dead door.
- **Apply / rollback** (both tested 2026-11-04: apply, rollback, re-apply):
  `~/.local/share/yakgrid-speech-router/apply.sh` and `rollback.sh [--unit]`. Each waits
  up to 8 min for `relay-quiet.sh` (no outbound connection from the relay process = no
  relayed speech/terminal session in flight), then backs the config up to
  `<cfg>.bak.<UTC timestamp>`, edits ONLY that target (`relay_target.py add|remove`, which
  never prints a setting), restarts the relay once. If the relay never goes quiet it
  changes nothing and exits 2. `--unit` also stops and disables the router.
- **Decision log** `~/.cache/livestack/demand-speech/placement.jsonl` (+ `router-...-routes`):
  bounded by size x files (32 MB x 4) and a 14-day age window, enforced by
  `livestack_node.ledger.JsonlLedger` via `DemandLog` (benchday rule 10). It holds the
  decision (candidates' readiness/load/region, ranking, fallback) and the outcome
  (success, cause, first-byte/partial/final ms), never audio, transcript or the `start`
  context (tests: `test_the_decision_log_holds_features_and_outcomes_never_...`,
  `test_batch_asr_logs_never_hold_...`; checked on the live host with a grep).
- **TTS mount (task 3.2):** `POST /tts` and `POST /tts/{path}` place on kind `polytts` (upstream `/tts` and `/tts/<path>`), with `voice_id` narrowed against `inventory["voice"]` before ranking (a node that does not advertise the voice is never a candidate, warm or cold). Speech rules apply: `retry_unavailable`, speech attempt budget, `route_failed` + `Retry-After` on exhaustion. `/tts` is operator-facing (not in the public speech vocabulary unless `YAKGRID_ROUTER_PUBLIC_ERRORS=1`), so engine refusal bodies reach operator callers. Tests: `test_tts_mount_*` in `tests/test_yakgrid_router.py`.
  HTTP speech (ASR and TTS) forwards `YAKGRID_SPEECH_ADMIT_WAIT_S` (default 6 s) as `X-YakGrid-Wait-S`
  when the caller set none, and bounds each upstream try by `YAKGRID_ROUTER_SPEECH_TIMEOUT_S` (default
  300 s) instead of `wait_budget` + LLM proxy timeout, so an admission queue or stalled node fails over
  within seconds rather than holding a slot for 10 minutes.
- **Files in the repo:** `node-py/examples/yakgrid-llm/systemd/speech-router/` holds the unit,
  the env example (YAKGRID_ROUTER_REV is the release sha), `apply.sh`, `rollback.sh`, `relay-quiet.sh` and
  `relay_target.py` exactly as installed on node-e (copy the scripts to
  `~/.local/share/yakgrid-speech-router/`).
- **Client-facing errors (benchday-nodes A.6).** Speech answers (`/v1/audio/transcriptions`,
  `/ws/transcribe`) and, with `YAKGRID_ROUTER_PUBLIC_ERRORS=1` (set in the speech env), every
  path speak a fixed vocabulary: `unauthorized` 401, `rate_limited` 429, `too_large` 413,
  `bad_request` 400, `unavailable` 503, as `{"error": <code>, "request_id": <id>}` and an
  `x-request-id` header. `unavailable` always carries `Retry-After` (the shortest advertised
  busy window, clamped 1..300 s, else 30); `rate_limited` carries it when the node sent one
  (a full queue does: the estimated wait beyond the caller's own budget). An engine's own 4xx/5xx is mapped, never passed
  through; success responses keep only `content-type`/`content-encoding`/`cache-control`.
  uvicorn runs with `server_header=False`; no `X-YakGrid-*` is ever set toward the client side.
  WebSocket: error frame `{"type":"error","error":<code>,"requestId":…,"retryAfterS":30}` then
  close `1013 unavailable` (post-admission upstream failure: `1011 unavailable`; `1000/1001`
  pass). `/yakgrid/route` answers `bad_request` and `/health` drops `detail` on a public router.
  **Diagnosis:** the cause (engine ids, device_busy reasons, hosts, attempt list) is logged as one
  JSON line `{"event":"router_public_error","request_id",...,"detail"}` to the router's stdout
  (journal) and stays in the route/decision records; find a failure by the id the client holds
  (`journalctl --user -u yakgrid-speech-router | grep <request_id>`). A caller's `X-Request-Id`
  is honoured only if it matches `[A-Za-z0-9._-]{1,64}`.
  **Relay contract (meshlink):** the router is not the last hop. The relay must still answer the
  phone from its own vocabulary and header allow-list (A.5) and must not forward the router's
  `request_id` as anything but an opaque log correlator; WS frames other than `error` (`started`,
  `partial`, `final`) are node protocol and pass through unmodified, so the relay owns scrubbing
  any engine-identifying field there. Tests: `test_yakgrid_router.py` (leak test with seeded
  engine/host/device strings and a positive control) and `test_yakgrid_router_ws.py`.
- **Code deploy and rollback are separate from `apply.sh` / `rollback.sh`.** Those two only add or
  remove the `yakgrid-asr` relay target and restart the relay; they never change router code. Router
  code lives in `~/.local/share/yakgrid-speech-router/releases/<rev8>/node-py` with a `current`
  symlink (the unit's `PYTHONPATH`/`WorkingDirectory`), and `YAKGRID_ROUTER_REV` /
  `YAKGRID_ROUTER_PUBLIC_ERRORS` in `~/.config/yakgrid-speech-router/env`. `deploy-router.sh <rev>`
  extracts the release from `$ROUTER_SRC_REPO` (a livestack checkout holding the commit), backs up the
  env (`env.bak.<ts>`, mode 600), sets both variables, repoints `current`, waits for `relay-quiet.sh`,
  restarts the user unit and checks `/health` `revision == <rev>`. `rollback-router.sh` (no argument:
  restore the newest env backup and its release; with `<rev>`: switch to that release) does the same
  steps in reverse. `DRY_RUN=1` with `ROUTER_BASE` / `ROUTER_ENV` pointed at a scratch directory
  skips the quiet check, restart and health probe. Copy the scripts next to the others.
- **A relay deploy drops the target.** benchday's `scripts/deploy-regional-relays.sh` regenerates
  `regional-relay-node-e-cn.json` from its own node table, which does not list `yakgrid-asr`, and
  restarts the relay without a quiet check. After any relay deploy run `apply.sh` again
  (idempotent: `no change` when present) and confirm the target with `relay_target.py`'s output.
- **Cold starts: the `warming` frame and the warm hint (2026-11-06).** A dictation placed on a
  provider that must load its model (or re-placed after a refusal) can sit silent past the
  client's ~10 s no-partial watchdog. Observed 2026-11-06 00:50:45Z: the Mac refused, the session
  moved to a cold node-f (~15 s load) and the watchdog fired first. Now:
  - **Client frame.** The router sends `{"type":"warming","protocol":1,"sessionId":"<the client's
    sessionId>","elapsedMs":<ms since the client's start>}` as soon as it knows the session may
    wait for a load: right after the client's `started` when the chosen provider's `asr` unit is
    not resident in the fleet view (`_target_cold`), and immediately on every re-placement after
    a refusal. A node's own `warming` frames (about once a second while its admission is pending)
    are forwarded too, now with `elapsedMs` and `expectedMs` (the node's last measured cold load,
    when known); every other field is dropped by the per-type whitelist. The frame has no
    reason, host or engine in it. **Client contract:** treat `warming` as "alive, still preparing":
    restart the no-partial watchdog on each one (they come within ~1 s of `start`, then ~1/s from
    the node) and, if `expectedMs` is present, allow `expectedMs` plus a margin from the first
    one; stop extending on the first `partial`/`final`/`error`. The first router-origin frame
    carries no `expectedMs`. The cause (`ranked cold` / `re-placed after a refusal`) is in the
    journal as `{"event":"router_warming",...}`.
  - **Warm hint** `POST /v1/audio/warm` (credential required: the caller's bearer, or a
    query token, forwarded to the node like a real session; a configured principal table must
    recognise it). Answer is always `202 {"status":"accepted","request_id":...}`; a probe learns
    nothing about the fleet. The router picks the likely provider(s) with the same ranking a real
    session uses (`YAKGRID_ROUTER_PREWARM_TARGETS`, default 1, max 2) and opens a short
    `/ws/transcribe` session on each: a `start` frame, i.e. ordinary request-driven admission, so
    YakGrid's planner grants and warms the provider. The session is closed when the node's
    `warming` frames stop for `YAKGRID_ROUTER_PREWARM_SETTLE_S` (2.5 s) or after
    `YAKGRID_ROUTER_PREWARM_MAX_S` (60 s); from then the provider's ordinary idle timer runs
    (60 s on the fleet), so a hint never keeps a provider warm longer than a real session would.
    No pin, no preload, no credential held by the router, no call to a node control surface.
    A provider asked within `YAKGRID_ROUTER_PREWARM_COOLDOWN_S` (30 s), or still being asked,
    is skipped; at most `YAKGRID_ROUTER_PREWARM_MAX_INFLIGHT` (4) run at once. Journal:
    `{"event":"router_prewarm","target","outcome":"settled|max|refused|failed|skipped","ms"}`.
    The hub calls it when a phone fetches the ASR manifest (relay mapping for this path is the
    relay owner's; the router side is complete).
  - **Journal visibility.** The unit and env set `PYTHONUNBUFFERED=1`; without it a
    redirected stdout buffered `router_public_error`, `router_warming` and `router_prewarm` for
    minutes (only startup lines reached the journal). The causes stay server-side.
- **Why the Mac refused "grant did not warm this provider" (2026-11-06 00:50:45Z, 00:51:19Z) and
  what changed.** The Mac's polyasr facade (process-node) reclaims its worker 60 s after the last
  session. The Mac's host broker kept the unit "resident" for `residency_grace_s` (90 s: a debounce
  so a busy node's one missed health probe is not an eviction, `_with_recently_resident`), so a new
  admission was granted as `resident` (decision ledger: reason `resident`, no `loaded on demand`,
  no `measured free`) and no warm was dispatched; `process_node.begin()` then found no worker and
  refused. 00:54:03Z was past the grace window, so the broker dispatched the warm (`demand:`
  decision) and it worked. Fixes: (1) a process-node facade now says `residence_authority: owner`
  in `/livestack/residence`, and `RestPeer.authoritative_absent()` makes the broker drop the sticky
  memory for any unit such an owner reports not resident (a busy or unreachable worker keeps its
  last residents in the facade, so its absence is a fact, not a sample); (2) `begin()` warms the
  unit itself under the grant when a stale belief reaches it anyway, instead of refusing.
  The broker fix needs the new `hostbroker.py` on the host running hostd; the facade fix needs a new
  process-node release (the Mac runs release `e2fb4bbace24e144`, 2026-10-29).
- **Not done yet:** the hub does not emit a `yakgrid-asr` route (a hub change, release
  train), so no phone reaches the target yet; TTS has no router mount; node-k (NA)
  has no router; tailnet phones still dial engines directly.

## Regional routing — a view that expires, a target that validates (2026-10-18)

openspec `yakgrid-regional-llm-routing`. Requests used to take one of two paths:
serve here, or ask this host's broker. A requester far from the fleet (a Nanjing
machine, a laptop, a hub) paid a round trip across the ocean before every
request. Now the requester can **route itself**: rank the fleet from its own
region over a cached view, and send straight to the serving node.

**Not a grant.** The cached fleet view (`/fleet`, 10 s TTL, up to
`YAKGRID_LLM_VIEW_STALE_MAX_S`=300 s stale when the fleet broker is unreachable,
then local / same-host only) is advice. The **target validates**:

| `x-yakgrid-routed: <router-id>;expect=warm\|cold;v=<n>` | the target does |
|---|---|
| `expect=warm` | serves from a resident, satisfying unit, queueing within `yakgrid_max_wait_s` when batch slots are full; otherwise `409 {"error":"route_stale","reason":"not_resident\|unsatisfied"}` **before any body byte**; never admits, loads or forwards |
| `expect=cold` or no `expect` | today's behaviour: may admit and load |
| `v` newer than the target supports | `409 {"error":"route_contract","router_version":…,"supported":…}` |

The router retries **once** on `route_stale`, a connection failure before the
response (a `not_resident` target is dropped from its cached view until
the next refresh); never after a body byte has reached the caller. A failure
answers `{"error":"route_failed","attempts":[…]}` naming every attempt.

**Eligibility before readiness.** `fleet_rank.rank(allow_regions=…)` applies the
region policy *before* warm/cold: a warm node in a forbidden region no longer
suppresses a cold node in an allowed one. Ranking uses the caller's vantage
(`region:<LIVESTACK_NODE_REGION>`), not the fleet broker's. Region policy comes
from the principal's allowance (`"regions": ["na"]` in the fleet principal table)
which a request may narrow with `yakgrid_regions` and never widen (403 naming
region and allowance); no allowance is unrestricted. A node with no declared
region is excluded when a policy is in force.

**What routes.** A speed preference (`trigger: speed`), or no resident,
in-policy local unit able to serve it (`trigger: no_warm_local`). A
request this node can serve warm never looks at the fleet. Peer shortcut on the
request path is **same-host and resident only**; warm-on-start keeps the wider
"resident or loading" holder check.

**One request id.** `x-request-id` is minted by the first node that routes a
request and carried unchanged: the router's route record
(`<host>-routes.jsonl`, `role: router`, with `trigger`, `vantage`, `regions`,
`regions_source`, `expect`, `view_age_s`, `view_stale`, `contract_version` and
each `attempts[]` entry) and the target's demand record (`request_id`,
`routed_by`, `outcome: route_stale` with `route_stale: <reason>`) join on it.

**The router.** `node-py/examples/yakgrid-llm/router.py` is a facade with zero
units, bound to `127.0.0.1:8188` on every machine that sends requests (GPU hosts
get none). Callers set `base_url` to `http://127.0.0.1:8188/v1`. It never
registers as a fleet node (so it can never be a target), holds no fleet token
(caller `Authorization`/`X-YakGrid-Owner` pass through unchanged), and parses the
request language with the same code as the facade (`request_language.py`).
`GET /health` reports `revision`, `region`, `fleet_url`, `contract`;
`POST /yakgrid/route` is the dry run. It routes `chat/completions`, `completions`,
`embeddings` (by the facade's one-embedding-space rule: a need met by embedders of
different models is a 400) and `classifier` (its `model` names the adapter, e.g.
`jemm`, which becomes the requirement `adapter.jemm` so only a node whose units
declare it can be chosen). Other `/v1` endpoints are node-specific and refused with a
404. Callers must **state a need, not a unit name**: a router cannot know which node
holds `llm_title`.

**Per-account isolation.** A router keeps no per-account state and shares only the
fleet's topology (the cached view). Each request's `Authorization` and
`X-YakGrid-Owner` reach the target exactly as that caller sent them (the router adds
none and strips none), its route record carries that caller's `principal` and
`owner_ns` (never a token), and quota, auth and ledger attribution stay where they
were: at the target and the fleet broker, per owner. Region allowances are per
principal (`regions` in the principal table).

Installed (2026-10-18, revision `51a44427`, plus public-tokyo from a source archive; node-a's fleetd also runs main since then, with `mesh_route_py` on its PYTHONPATH): node-l, node-b (na);
node-d, node-e, node-c WSL (cn; WSL2's mirrored loopback means the same
router answers Windows-native callers); node-i (cn, macOS launchd agent, source archive, added
2026-11-21 at `d42d4e01`). Regional fleet brokers: `na` is
livestack-fleetd on node-a:8801; `cn` is `yakgrid-fleetd` on
relay-a:8801 (`http://100.64.220.1:8801`; moved from node-e 2026-11-21 so the
broker sits on the small always-on Nanjing relay box rather than a working computer;
installed by the same rollout, whose fleetd=0 rows retire a leftover copy; the relay
row runs from node-a, see the script; node-d's `livestack-fleetd-cn` is a
separate token-rollout rehearsal). There is no cn LLM node yet, so cn routers rank na
nodes cross-region, distance `unknown` (no measured cn link rows).

Dry runs, as shipped (`POST /yakgrid/route`, body `require:class=llm,params_b>=100`):

```
tower (na entry, 27B resident, flash_next only on node_g):
  decision=forward trigger=no_warm_local chosen=http://100.64.239.1:8188 expect=warm
  vantage=region:na regions=[] regions_source=none view_age_s=0.0 contract_version=1
node-e router (cn entry):
  decision=forward trigger=router chosen=http://100.64.239.1:8188 expect=warm
  vantage=region:cn regions=[] regions_source=none view_age_s=1.0 contract_version=1
```

Forced stale route (verified on the real fleet): a warm-routed request straight to the
tower for a unit it does not hold answers `409 route_stale/not_resident` and loads
nothing; a router fed a stale view claiming the tower held it retried onto node_g
(`attempts: route_stale/not_resident, ok`) and the two records joined on `x-request-id`.

```sh
scripts/yakgrid-router-rollout.sh                 # install/update every requester machine
scripts/yakgrid-router-rollout.sh --status        # revision, region, dry run per host
scripts/yakgrid-router-rollout.sh node-l --rev <sha>
```

For a running Linux archive requester with no local fleet broker, stage and
verify the exact previous and next revisions before activation. Use the
serving contract's revision for the new pin.

```sh
scripts/yakgrid-router-rollout.sh <host> --guard-from <previous-sha> --rev <sha> --check-only
scripts/yakgrid-router-rollout.sh <host> --guard-from <previous-sha> --rev <sha>
```

The guard verifies the existing files, unit, process, loopback listener,
health and settings. It stages the new source privately, checks its import
and waits up to 420 seconds for two seconds without a pending or connected
reader. A second check on the requester covers arrivals during validation.
A busy deadline leaves the old installation active. This is for a zero-unit
requester only. Model servers require the host drain.

Check the activation mode printed by preflight. The first transition from
a legacy archive still has a brief connection gap. When both archives
support `exec-v1`, the guard keeps the existing loopback listener. After
the same reader checks the managed process drains its server, retains the
kernel listen queue and executes the new revision. New arrivals can wait
on that queue subject to backlog and caller deadlines. The guard verifies
the new revision and the original PID and listener. An unsupported target
or a missing advertised capability stops that upgrade. The process signal
is private to the guard and requires the locked archive exchange. A failed
activation retains a single previous source and settings pair in
`~/.local/share/yakgrid-router/activation-recovery` and stops further guarded
changes until the operator reconciles it.

Routers are pinned to the revision the serving nodes report on `/health` (both
must run the same routed-request contract), **not** to what repo-sync last
pulled: after redeploying a GPU node, run the rollout. It installs a dedicated
worktree + venv under `~/.local/share/yakgrid-router`, a systemd user unit
(launchd agent on macOS), starts it, and fails the host unless a dry run names a
target. Idempotent: a second run says "no changes". One fleet broker per region
(same code); `YAKGRID_LLM_FLEET_URL` names the region's.

**A router counts its own sends** (`own_sends.py`, 2026-12-11). A node's load sample is
10-20 s old when a router uses it, about as long as an LLM call, so a burst used to land on
one server while another sat free. The router adds what it sent and takes off what was
answered since `load.measured_at`. LLM targets only; other routers' sends stay unknown.

**Not in this change** (stated so it is not assumed): fairness between routers
(each ranks independently; a burst from two requesters can land on one node and the
target's queue/429 is the backstop), a global rate view, and negative caching
beyond dropping a stale target until the next refresh.

## One host-RAM ledger for both planners — drain, don't kill (2026-10-18)

Two planners place work on one machine's RAM: the host broker (model servers;
a Strata unit declares `ram_gb` 45) and workload placement (task attempts; an
e2e attempt may grow to 10 GiB). Each saw the other only by guessing. The
broker's host pool was MemAvailable − reserve, so an attempt promised 10 GiB
that had touched 2 left 8 GiB that LOOKED free. Placement charged a model
server its learned peak whenever its units were cold, so a Strata nobody was
using held ~40 GB of node-g's 60 and its task workers sat idle.

`livestack_node/host_ledger.py` is one ledger per machine: small JSON entries
in `~/.local/state/livestack/host-ledger/` (`LIVESTACK_HOST_LEDGER_DIR`), each
refreshed by its writer and lapsing when the writer dies.

| entry | written by | means | read by |
|---|---|---|---|
| `attempt <id>` | the workload worker running it (every report) | this attempt may grow to `claim_bytes` (its cgroup cap) | host broker: pool −= Σ max(0, claim − cgroup current) |
| `service <cgroup>` | a node whose units declare `ram_bytes` (`serve.attach`) | the host broker plans this cgroup's host RAM | worker `HostView`: no learned-peak charge while cold |
| `load <unit>` | host broker: `waiting` when `/admit` defers it for host memory, `loading` while it loads | this much RAM is about to be taken | worker `HostView`: charged in full |

**The policy, the owner's decision:** a model load DRAINS, it never kills. A
load refused for host memory is written `waiting`; workers then report it as
the planned service's outstanding transient (`peak_bytes = current +
outstanding`, `resident = outstanding == 0` — the fields the deployed authority
already accepts), so placement stops admitting new attempts there; running
attempts finish normally; the load then fits. yakgrid-llm keeps asking while
the defer names host memory (`YAKGRID_LLM_DRAIN_WAIT_S`, default 900 s, poll
`YAKGRID_LLM_DRAIN_POLL_S` 5 s) — asking is what keeps the `waiting` entry
alive, and giving up lets it lapse. The wait is on the demand record
(`drain_ms`) and in the refusal the caller gets if the bound is reached.

**Rollout in any order.** Old workers write no attempts, so the broker
subtracts nothing (today's behaviour); without a `service` entry workers keep
charging the learned peak (today's behaviour); the authority sees only fields
it already validates. Measured arithmetic, node-g (57 GiB available, 8 GiB
reserve, Strata's learned peak 38): cold Strata left attempts 11 GiB before,
49 GiB after; a waiting 45 GiB load leaves 4, so a 9 GiB e2e attempt waits.
Tests: `tests/test_host_ledger.py`, `tests/test_host_ledger_drain.py`,
`tests/test_yakgrid_llm_loop_blocking.py` (the node's drain wait).

**Verified live on node-g (2026-10-18, broker and workers on 514c1f33):** a
real probe attempt's claim appeared on the ledger; with Strata cold, the
headroom the workers report for attempts went from ~7.5 GiB to ~40 GiB; a Strata
load published `load flash_next 45 GiB (loading)` and the entry cleared when the
unit became resident (12 s). NOT yet exercised live: a load actually DEFERRED by
attempts' claims (the drain itself) — unit-tested against the real broker and
HostView, but not staged on the pilot, where it would have blocked the live E2E
queue.

What it does NOT do: preempt a running attempt (by design); reserve ahead of
demand (a cold model holds nothing until a request needs it); span machines
(each ledger is one host's — placement across hosts is still the fleet's).

## Scheduler policy — the target choice is a tunable, recorded policy

The fleet broker's per-job target choice (`fleet_scheduler.schedule()`) runs as the
compiled policy `livestack.fleet.choose_target` (jingway's compiled-policy tier). The
structure is code, the weights are a versioned artifact. Change:
`openspec/changes/scheduler-policy-routine/`.

- **Native vs reference** — `LIVESTACK_POLICY_NATIVE`: `0` pure-Python reference only;
  `auto` (default) the Rust module `livestack_policy` when importable, else the reference
  and degraded; `compare` runs both, ACTS ON THE REFERENCE, counts every disagreement and
  writes each case to `$LIVESTACK_POLICY_DIR/mismatches/` (≤ 100 files).
- **Artifacts** live in `$LIVESTACK_POLICY_DIR` (default `~/.local/share/livestack/policy/`):
  `<policy_id>.active.json`, `.previous.json`, `.shadow.json`. They are changed ONLY by
  `PUT /fleet/policy/{policy_id}?role=active|shadow` (principal with `policy_admin`;
  403 with fleet auth off, 503 without the native validator, 422 listing every
  violation). No file → compiled defaults (= the pre-policy scheduler exactly) and
  degraded `policy_artifact_missing`. A file that fails validation leaves the previous
  artifact in force.
- **Revert without anything else running** — `POST /fleet/policy/{policy_id}/revert`
  swaps `.previous.json` back in. No model, no improver needed.
- **Records** — every `/fleet/admit` that CHOSE a target is written, non-blocking, to
  `$LIVESTACK_POLICY_DIR/records/livestack.fleet.choose_target.jsonl*` (jingway
  `policy_decision/v1`), bounded by `LIVESTACK_POLICY_RECORDS_MAX_MB` ×
  `LIVESTACK_POLICY_RECORDS_FILES` (default 128 MiB × 16 ≈ 41 days at the measured
  ~885 granted admits/h); `LIVESTACK_POLICY_RECORDS_AGE_DAYS` unset = age pruning off.
  Refusals are NOT written there (counted as `skipped_no_choice`); they stay in the
  decision ledger. Lease release/expiry appends outcomes (`lease_held_s`,
  `lease_expired`, and `caller_ok`/`job_wall_s` when the caller sends
  `{status, wall_s}` on release). The admit ledger record carries only a pointer.
- **Self traffic** — principals in `LIVESTACK_POLICY_SELF_PRINCIPALS` are flagged
  `self_traffic` and excluded from tuning objectives by default.
- **Reading it** — `GET /fleet` → `policy` and `GET /fleet/policy/{policy_id}`: `source`
  (`file`/`defaults`), active/previous versions, `mode`, mismatches, recorder stats,
  `skipped_no_choice`, and a `degraded` list (`policy_artifact_missing`,
  `policy_artifact_invalid`, `policy_native_mismatch`, `policy_native_unavailable`,
  `policy_records_unavailable`, `policy_records_dropped`, `policy_records_error`,
  exploration disabled for lack of the native module). Empty list = healthy.
- **Tuning** — `fleetd`'s `npm run policy-improver -- --once` (env
  `LIVESTACK_POLICY_IMPROVER_DB`, `LIVESTACK_POLICY_BIN` = the `livestack-policy`
  replay CLI, `LIVESTACK_POLICY_DIR`) proposes; a person promotes with
  `npm run policy-approve -- <proposalId> --shadow|--activate` and reverts with
  `npm run policy-revert -- livestack.fleet.choose_target`
  (`LIVESTACK_POLICY_ADMIN_TOKEN_FILE`). Nothing promotes itself.
- **Hand-authored revisions** (exploration, a confirmed objective) go through the ledger
  too: `npm run policy-publish -- <artifact.json> [--confirm-objective]` — `parent_version`
  must be the ledger's active version; the version comes from `livestack-policy artifact
  hash`. Never a raw `PUT`: the ledger would disagree with the broker and the improver
  stops with `policy_projection_drift`.

## Speed intent — what an SLA deadline actually gates

`Sla.INTERACTIVE | NORMAL | BATCH` sets a default deadline slack (30 s / 30 min /
12 h), and a target is a candidate only if the job can **START** within it:
`ETA = 0` for a running node with room, `provision_latency_s` for a pool that has
to be spun up first. A caller may override the class with an explicit `deadline`.

It gates STARTING, not finishing (corrected 2026-09-22 — `_eta` used to add the
job's own estimated runtime). That made an interactive request with the default
60 s estimate infeasible on an idle fleet, refused with *no feasible target meets
the deadline now* — the same sentence a full fleet produces. Nothing was hitting
it, because every caller on this fleet sends `batch`.

The consequence worth knowing: **interactive work can never burst onto a cold
pool.** 240 s of provisioning does not fit inside 30 s of slack, by arithmetic
rather than by a rule someone has to remember. An interactive request either
lands on a node with room now or is queued; it is never held waiting for a
machine to boot.

## Unmet demand — how a refusal becomes a burst

`POST /fleet/admit` answers one job and keeps nothing; the supervision loop plans
over a queue its caller hands it. Nothing joined the two, so a job the broker
answered with `Queue` never reached a plan and a burst the scheduler would have
authorised never happened.

The join is a **decaying signal, not a queue**. A capacity refusal is recorded in
a bounded, in-memory register with a short TTL (`LIVESTACK_DEMAND_TTL_S`, default
120 s; `LIVESTACK_DEMAND_MAX` shapes, default 256). `POST /fleet/plan` adds live
demand to whatever jobs the caller passed, and `GET /fleet` reports it.

Why not a queue: a queue can hold work whose caller gave up ten minutes ago, and
renting a machine for it spends money for nothing. Demand has to be CURRENT to
justify spending, so a caller that stops retrying stops counting — and the retry
behaviour callers already have is what keeps a live signal alive. A restart
forgetting the register is correct for the same reason.

Two things it deliberately does not do. **A quota refusal is never demand**: an
account at its ceiling does not need a bigger fleet, and renting one would not
admit its next job. And **forty refusals of one shape are one job, not forty** —
a pool instance serves several concurrent jobs, and the pool's own
`max_instances` plus the next tick are what scale it further.

## Provisioning — the fleet renting a machine, and knowing that it did

`schedule()` has always been able to emit `Provision`. Nothing dispatched one,
because nothing declared a pool to provision INTO and nothing recorded a create
durably enough to be safe. Both now exist.

**Pools are operator configuration, not discovery.** `LIVESTACK_FLEET_POOLS` is a
JSON list: which machine shape, in which region, at what price, up to how many at
once. Livestack cannot learn willingness or price from a cloud API. With none
declared the broker plans and admits exactly as before and can never provision —
the right behaviour for every host broker and for a fleet broker nobody has given
a budget to. A malformed value yields **no** pools and says so at startup, for the
same reason a malformed quota does: half a pool list is a fleet bursting into the
wrong region at the wrong price.

```
LIVESTACK_FLEET_POOLS='[{"id":"heyuan-spot","provider":"aliyun","tier":"SPOT",
  "region":"cn-heyuan","instance_type":"ecs.g8i.2xlarge","cost_per_hour":2.1,
  "max_instances":2,"kinds":["llm"]}]'
LIVESTACK_FLEET_WORKER_ENV='{"LIVESTACK_BROKER_URL":"http://100.64.215.1:8801"}'
```

**One logical operation results in at most one billed create.** Everything in
`fleet_operations.py` serves that sentence. `creating` is written to disk with an
idempotency key BEFORE the provider is called, so a process that dies in between
comes back to that row, marks it `uncertain`, and RECONCILES it by asking the
provider — it never retries. `uncertain` is a first-class state, because "the
provider did not answer" is not "the provider said no", and a control plane that
cannot tell them apart will eventually choose the expensive reading of silence.

A **claim** is atomic across the owner's ceiling, every enclosing prefix ceiling,
the slots already leased and the creates already in flight, under one writer lock.
Checked separately, two claims at the boundary both pass.

`announced` requires a **correlated** receipt: the fleet broker puts
`LIVESTACK_OPERATION_ID` in the instance's boot environment, the node announces it
back (`announce.node_operation_id`), and only a node carrying *this* operation's id
and reporting `ready` greens it. "A fresh node appeared" is a coincidence that
happens to be true most of the time, which is the worst kind of evidence to bill
against. `released` requires a drain claim, an empty node and a final authoritative
re-check under the writer lock — `schedule()`'s `Deprovision` is a proposal
computed from a view, never a proof.

Bound (rule 10): the store is `fleet-operations.sqlite3` beside the decision
ledger, at most `LIVESTACK_OPERATIONS_MAX` records (default 5000), enforced by the
store itself on every claim and deleting only TERMINAL rows.
`LIVESTACK_OPERATIONS_AGE_DAYS` is UNSET by default and unset means the age window
is **disabled**. A pending create is the one thing this store exists to remember,
so a bound that could forget one would trade a bounded disk for an unbounded bill.

Design: `_plans/fleetd-wovine-jev.md`. Requirements (current truth):
`openspec/specs/fleet-provisioning-operations/`, `fleet-supervision-loop/`,
`fleet-incident-classification/`. Activation — declaring pools, and promoting the
classifier out of shadow — is `openspec/changes/fleet-provisioning-activation/`.

## Endpoints

Broker (`hostd`, default `:8799`):

- `GET /` → the fleet resource map, for a person (see "The page").
- `POST /admit {"kind": "align"}` → `{granted, device_id, plan}` — make room *before* a load.
- `GET /status` → per-node residence snapshot + last-evicted bookkeeping.
- `GET /plan` → dry-run desired plan, no dispatch.
- `GET /yakgrid/faults`, `POST /yakgrid/faults`, `GET /yakgrid/faults/work?part=` → what is broken, claims on it, and
  what a card did before it failed. See "Broken cards, hosts and services".
- `GET /peers` → membership: per-peer state, how long unseen, last probe error.
- `GET /fleet` → the whole-fleet view (fleet broker; a host broker answers it
  too, for the nodes it knows).
- `GET /fleet/rank?kind=&regions=&require=` → where a request for `kind`
  should start. See below.
- `POST /fleet/plan` → the whole plan for a caller-supplied queue. A **read**:
  it reserves nothing. Reports the actions, the pools excluded and why, the
  reservations outstanding, and `uncertainty` — the inputs the fleet did not
  actually know.
- `POST /fleet/operations` → claim, then act. `{"action": {...}, "plan_version":
  ..., "idempotency_key": ...}`. The claim is a durable, synchronous write; the
  provider call is not, so losing the reply costs nothing.
- `GET /fleet/operations` / `GET /fleet/operations/{id}` → what is outstanding,
  and the correlated facts about one operation. See "Provisioning" below.

Node (`/livestack` facade): `GET /capability`, `GET /health`, `GET /residence`
(now includes `device_mem`), `POST /lease`, `POST /lease/{id}/heartbeat`,
`POST /lease/{id}/release`, `POST /model/warm`, `POST /model/evict`.

A batch consumer (e.g. the meeting-digest pipeline) is a good YakGrid citizen: it
`/admit`s, holds residence leases on the units it needs for the run (heartbeated,
released in `finally`), and keeps non-GPU work (LLM digest, embeddings) off the card.

## Asking for a node that HAS the thing

`GET /fleet/rank` orders every node serving a kind by *measured* distance and
nothing else. What a caller may state alongside it:

```
GET /fleet/rank?kind=polytts&regions=na&require=voice:3240e992b30405b7
```

- **`regions=`** is the caller's policy about WHERE the work may run. The
  broker applies it and reports every exclusion with its reason. It does not
  decide the policy — that is the caller's — it applies one it is handed.
- **`require=`** is what the work NEEDS, as `key:value` clauses. A node is a
  candidate only if it ADVERTISES the entry, in the `inventory` it publishes
  on `/capability`. A list entry matches any member, a scalar matches itself,
  and **silence is never a match**: a node that cannot say it has the voice
  cannot be sent a request for that voice, the same rule an unknown region
  already gets.

A node publishes its inventory by passing `inventory=` to `attach()` — a
mapping, or a zero-arg callable when the answer changes at runtime:

```python
attach(app, kind="polytts", …, inventory=lambda: {"voice": list(voice_registry)})
```

**Why this exists.** A polytts serves `polytts` wherever it runs, but a
synthesis names a `voice_id` and a voice exists on the node it was cloned on.
Placement that knows only the kind sends an English item to the node holding
57 Chinese clones and gets `404 Unknown voice_id` — the placement layer having
done exactly what it was asked, because it was asked the wrong question. The
answer is not a table of which host holds what: that table is wrong the first
time somebody clones a voice.

Refusals name the rule that refused:

```
no polytts target advertising voice=v1: http://…:8100 (does not advertise
voice=v1 (advertises voice))
```

Capability is applied AFTER region so the reason names the rule that actually
emptied the list; run first, it emptied `targets` and the region filter
overwrote its message with "no polytts target in na" — true, and not why.

### Cold nodes

For a multi-model node, the ranker measures room for units that can serve
the request. A resident sibling counts as warm only if it meets the same
requirements. A trial model needs a request that names its specialism.
For instance, if a card has 12.7 GB free and the requested unit needs
9.1 GB, listing an unrelated 22.5 GB model first cannot exclude the card.

Each eligible cold unit can reclaim only lower-priority idle residents on
its own device. A fit without eviction ranks ahead of a fit needing eviction
within the same distance band. Missing measurements leave the decision to
the host broker. The fleet records a memory refusal only when every eligible
unit has a measured shortfall, and names the unit closest to fitting.

A node whose model loads on demand reports `ready: false` when nothing is
resident. That is cold, not broken, and it used to be filtered out of
placement entirely — so the first request after an idle eviction had nowhere
to go and nothing could ever warm it. Measured on node-a 2026-09-18:
a restarted polytts left its consumer failing every item with `no polytts
target in na` while the node sat there, healthy and empty.

A warm node still wins every time; a cold one is used only when there is no
warm one anywhere, and the answer says so — `cold, and the only polytts;
band<50 (3ms)` — because a caller about to wait two minutes for a load
deserves to know that is what it is waiting for. A node the roster has given
up on stays filtered, however empty its card.

## Config (env)

| Var | Default | Meaning |
|---|---|---|
| `LIVESTACK_PEERS` | localhost polyasr/polytts/chipgen | comma-separated `/livestack` base URLs |
| `LIVESTACK_HOST_ID` | `node-d` | this host's id |
| `LIVESTACK_VRAM_GB` | `24` | per-device budget (policy ceiling) |
| `LIVESTACK_RESERVED_GB` | `2` | activation/driver slack never allocated |
| `LIVESTACK_REPLAN_INTERVAL` | `5` | reconcile-loop period (s); `0` disables |
| `LIVESTACK_DEVICES` | — | JSON per-device capacity for multi-host federation |
| `LIVESTACK_BROKER_PORT` | `8799` | broker HTTP port |
| `LIVESTACK_DISPATCH` | `apply` | `apply` = host broker (warms/evicts/reclaims its own host). `observe` = **fleet broker**: same planning, same `/fleet`, dispatches nothing |
| `LIVESTACK_CAPABILITY_TTL` | `15` | seconds a node's `/capability` is cached for `/fleet`. That surface is polled, and a probe to Nanjing costs 0.5-1.5 s |
| `LIVESTACK_PEER_SUSPECT_SECONDS` | `45` | unseen before a peer is `suspect` |
| `LIVESTACK_PEER_MIA_SECONDS` | `600` | unseen before a peer is `mia` |
| `LIVESTACK_PEER_PRUNE_SECONDS` | `86400` | unseen before a peer is forgotten — registered peers **and seeds**, so a moved/renamed node (or a loopback seed shadowing a mesh-registered one) stops sitting in `/fleet` as `mia`. Logged at start and per prune (`pruned absent peer: <key> (<source>, unseen <s>s)`). A pruned seed returns at the next broker start; a registered peer when it announces. `0`/`off` disables; any other non-positive or non-numeric value refuses to start |
| `LIVESTACK_DEVICE_ID` | derived | this node's device id; derived from the CUDA device UUID / MLX when unset |
| `LIVESTACK_NODE_HOST` | `127.0.0.1` | read by NODES: the address a node announces ITSELF at. Loopback is right for a broker on the same machine and wrong for one anywhere else — an unreachable registration sits `suspect` forever with a connect error, looking like a dead node rather than a bad address. A node cannot infer this, so it is the operator's to state |
| `LIVESTACK_BROKER_URL` | `http://127.0.0.1:8799` | read by NODES: a **comma list** of brokers to report for duty to. One entry is a node and its host broker; two is the fleet case. An announce reaches all of them and fails only if none answered — a fleet broker being down must not make a node look unregistered to the broker that arbitrates its card |
| `LIVESTACK_MESH_ENABLED` | unset | `1` attaches this node outbound to the mesh relay; `0` refuses even a daemon-id-shaped `LIVESTACK_NODE_HOST`. Any other value RAISES — the node must not guess whether it belongs on the mesh. Unset, mesh is on iff `LIVESTACK_NODE_HOST` is daemon-id-shaped (no dot, no `://`) |
| `LIVESTACK_NODE_HOST` (as daemon id) | `127.0.0.1` | a daemon-id-shaped value (`gpu-box-7`) IS the node's mesh name: it resolves to `mesh://<realm>/<value>/livestack` with no second flag. A value with a dot or scheme is a hostname/URL as before |
| `LIVESTACK_MESH_DAEMON_ID` | — | the node's mesh identity (wins over a daemon-id-shaped `LIVESTACK_NODE_HOST`). Required when mesh is enabled and the host is not daemon-id-shaped; identity is this id, NOT the ed25519 key — key rotation must not mint a new peer (DR-2) |
| `LIVESTACK_MESH_DAEMON_KEY` / `_FILE` | generated per boot | the daemon's ed25519 key answering the relay's challenge. Unset ⇒ generated ephemeral and logged — identity rides on `daemon_id`, so nothing the fleet can observe changes. The `_FILE` form carries the fleet's 0600 discipline and wins over the inline value |
| `LIVESTACK_RELAY_URLS` | — | comma list of relay base URLs (`wss://relay:443`) the node attaches outbound to, and callers open doors on |
| `LIVESTACK_RELAY_IDS` | — | JSON map relay URL → relay id (the `bdrt1`/`bdsr1` claims name it; a guessed id is a refused attach, and a refused door must not read as a dead relay) |
| `LIVESTACK_RELAY_REALM` | `livestack` | the relay realm this node/caller belongs to. Caps must wear the realm's token cosmetics or the door refuses them (cross-realm spoof shape) |
| `LIVESTACK_RELAY_KEY` / `_FILE` | — | the realm minting key (ed25519, PKCS#8): signs `bdrt1` attachments (node side) — `0600` discipline, `_FILE` wins |
| `LIVESTACK_RELAY_CAP_KEYS` | — | the caller-side cap-key ring, same JSON the relay's `relayKeyRingFromEnv` accepts: `[{"kid","secret","active"}]`. Every key verifies until its tokens pass TTL + grace; `active` mints. Rotation = presenting a ring with the next key active |
| `LIVESTACK_RELAY_CAPABILITY_TYPE` / `_AUDIENCE` / `LIVESTACK_RELAY_ATTACHMENT_AUDIENCE` | realm defaults | the realm's token cosmetics (DR-4) — set to match the relay's realm record at deploy time; a mismatch is a named refusal, not a silent fallback |
| `LIVESTACK_RELAY_QUOTA_MAX_STREAMS` / `_MAX_REQ_PER_MIN` / `_MAX_STREAM_SECONDS` | relay defaults | the caller-side declaration of the relay's per-account quota (DR-3). Stacked limits: the relay caps streams per realm+account at the door, `LIVESTACK_ACCOUNT_QUOTA` caps slots per account at admission |
| `LIVESTACK_MESH_SUSPECT_PROBE_S` | `10` | the fast re-probe cadence while a mesh peer carries a NAMED degradation (`mesh_tunnel_down`, `relay_quota`). Age still owns `mia` — the override never applies there, so a long-dead seed is not re-dialled forever |
| `LIVESTACK_ACCOUNT_QUOTA` | — | max concurrent fleet slots ONE account may hold. **Unset = no ceiling**, the right default for a single-operator fleet and the wrong one the day strangers can register. A refused admit is a **429** naming the count, never a silent demotion |
| `LIVESTACK_ACCOUNT_QUOTAS` | `{}` | per-account overrides. Quote it for systemd: `Environment='LIVESTACK_ACCOUNT_QUOTAS={"acct": 3}'` — bare double quotes are stripped |
| `LIVESTACK_FAIR_SHARE_PENALTY_S` | `30` | seconds of urgency an account forfeits per slot it holds, applied to the deadline ordering. `0` disables. A no-op on a single-tenant fleet |
| `LIVESTACK_LEDGER` | `1` | `0` disables decision-ledger emission |
| `LIVESTACK_LEDGER_DIR` | `~/.cache/livestack` | where ledgers are written |
| `LIVESTACK_LEDGER_MAX_MB` / `_FILES` / `_AGE_DAYS` | `32`/`4`/— | the ledger bound. `_AGE_DAYS` unset ⇒ age window DISABLED |

## Where it runs

- **node-d** (RTX 3090, 24 GB): `livestack-hostd.service` brokers `polyasr` +
  `chipgen` (+ `polytts` where present). CUDA meter.
- **node-b** (Apple Silicon, 36 GB unified): `io.zigzag.livestack-hostd`
  brokers `polyasr` (MLX) + `polytts` (MLX). MLX meter.
- **node-e** (no GPU): `livestack-buildd.service` — the peerless **build broker**
  (:8800) arbitrating lodestar build hosts; see "Build hosts" above.
- **node-a** (2x RTX 3090): `livestack-hostd.service` (:8799) brokers
  `polyasr` x2 + `polytts` + `yakgrid-llm`; **`livestack-fleetd.service` (:8801)**
  is the fleet broker — observe-only, peers on all three GPU hosts.
- **node-g** (Ryzen 7 9800X3D, 60 GB DDR5, RTX 3090, driver 595): `livestack-hostd`
  (:8799) brokers `polyasr` + `polytts` + `yakgrid-llm` (:8188, one unit: `flash_next`
  through Strata 0.1.45 at `~/strata/strata`, cold until a request needs it). Units file
  `/etc/yakgrid/llm-units.json`; the pilot runs livestack branch `agent/strata-vram-budget`
  from `~/worktrees/livestack/strata-vram-budget` (`PYTHONPATH` in the unit).
- **node-f** (build/test host): `yakgrid-embed-gemma.service` (:8230) — the fleet's
  one embedder (`serve_gemma`, EmbeddingGemma 2, `kind=embed`). The MiniLM node
  (`yakgrid-embed-cpu.service`, :8220) was stopped and its unit, env file and model
  files deleted on 2026-10-12; its `residence` entry may still appear in the
  livestack-workloads worker config until an operator removes it.

## Tests

```
cd node-py && python -m pytest -q          # planner, broker, facade, federation, lease
cargo test -p livestack-shared             # the Rust residency core
```

## Contracts are the interface to Benchday (services-own-their-streams)

YakGrid publishes its facts and answers its requests through the local ingress of the Benchday daemon on its
host, with the Python producer SDK (`node-py/livestack_node/streams/benchday_streams`, vendored unchanged from
benchday `packages/benchday-plugin-api/sdk/python`). Code: `node-py/livestack_node/streams/` (`host_facts`,
`fleet_facts`, `workload_authority`, `request_authority`, `runtime`; `lane` is a stdlib-only driver). Everything is
OFF unless `YAKGRID_STREAMS=1` (optional `YAKGRID_STREAMS_SOCKET`, `YAKGRID_STREAMS_DIR`, `YAKGRID_UNITS_GLOBS`).

| Contract | Kind | Producer / authority |
|---|---|---|
| `yakgrid.host/1` | state, one-per-host | each host broker: unit-declaration digest, mtime, `drift` against the digest a reviewed deployment recorded |
| `yakgrid.fleet/2`, `yakgrid.jobs/1` | state | the fleet broker (`yakgrid.fleet/2` is one-per-realm; a second broker is refused `authority_conflict`) |
| `yakgrid.workload/1` | durable intent, one-per-realm | Livestack's WorkloadStore authority; `submitted < admitted < placed < running < done`, every terminal carries `attribution` (`workload` / `infra` / `unknown`) and a reason, durable in the intent ledger |
| `yakgrid.request/1` | durable intent, one-per-host | host and fleet brokers; `require`/`prefer` in the request language, refusals `requirement_inexpressible` (names the clause) vs `unsatisfiable` |

Operator flow: a native producer first runs in SHADOW beside the Stage 1 adapter (the daemon compares field by field
and counts), then the operator lists the contract in `<daemon state dir>/streams/producer_preference.json`
(see benchday `docs/native-service-producers.md`). Inference calls, audio and job payloads stay on their own
transports; a partial refers to large bodies only by reference `{ref, digest, bytes, media}`.

`workloads.service` passes its recovered `WorkloadStore` and `server.blobs` to
`start_for_workload_authority`; the factory's default resolver reads a bounded
JSON request from the authenticated principal's CAS namespace and verifies
`application/json`, the one-MiB limit, exact size, SHA-256, UTF-8 and object
shape before normal strict WorkloadStore admission. The stream intent ID is the
durable WorkloadStore request key. A source-matched framed-ingress integration
test covers real stores, replay, strict refusals, attribution, cancellation and
the WorkloadStore decision ledger. The older
`spec_resolver_unconfigured` gap note is no longer current. HTTP remains the
bounded CAS data plane; it is not a workload-job submission or outcome path.

The Stage 1 `yakgrid.fleet-source` adapter reads flat keys the live `/fleet`
does not emit, so shadow divergence is expected until it is corrected (set
`shadow_ignore` for the three rings, `degraded`, `degraded_truncated` and
`host_id` meanwhile).
`/peers`, `/status`, `/fleet`, `/fleet/rank`, `/fleet/operations` and `/fleet/ledger` still have callers
(benchday's poll-mode roster and `fleet_rank`, fleetd) and are NOT removed from hostd's listener.


## A prompt's stable part is read once (2026-12-10)

`yakgrid_prefix: {"message": 0, "chars": N}` says the first `N` characters (code points) of that message, and every
message before it, are the same on every call. An engine that can resume only from near an earlier prompt's end
(llama.cpp with a hybrid model) then reads that part once on its own, so a long changing tail no longer costs the whole
prompt again. Mark the fixed rules, never anything that varies. A hint: it changes speed, never the answer. From
Jingway: `withStablePrefix(rules, fn)`. (`examples/yakgrid-llm/prefix_prime.py`)


## LLM queue offers and caller wait budgets (2026-10-19)

`yakgrid_max_wait_s` is the caller's maximum **queue wait**, a finite number
between 0 and 3600 seconds (default 300; zero means immediate capacity only).
A warm batch that is full remains an offer: it does not return `route_stale`
just for saturation. Admission atomically compares the queue's predicted wait
with the budget, then waits for an engine slot (by `yakgrid_urgency`, then FIFO). Queue bounds still apply.
An estimate beyond budget gives 429 `wait_budget_exceeded`; an accepted request
whose actual wait reaches the deadline gives 429 `queue_deadline_exceeded`.
Routers must not retry them onto a cold replica. A refusal that comes back within 2 s
(`fleet_route.PROMPT_REFUSAL_S`) is sent once more, to a loaded target whose offer shows a
free slot; if that refuses or cannot be reached, the caller gets the first refusal. One that
comes after a wait is final.
Cancellation removes the waiter and cannot strand a background thread or slot.

Residence `units[].queue`, per-unit fleet inventory, and `/yakgrid/route`'s
`local[].queue_offer` publish `estimated_wait_s`, `estimated_service_s`, queue
counts, sample count, estimate source, and `approximate: true`. The dry run also
shows `request_service_s`, the caller's budget and whether the offer fits it.
When measured decode speed exists, output-token bounds and measured first-token
latency give the initial service forecast. For single, non-streaming chat
requests with an explicit limit of 1 through 256 tokens, an estimate more
than twice the recent 90th percentile is charged at that percentile once
there are 12 complete, local HTTP 200 replies for that unit and exact limit.
The serving process keeps 64 groups of 96 timings for up to one hour and
starts empty. The local queue offer and node demand record show
`service_price` with the limit, sample count, original decode estimate,
seconds charged and source (`decode_bound`, `short_duration`, or
`queue_default` when there is no decode estimate). Missing seconds
defer to the queue's advertised estimate. The queue simulates the
batch slots using active expected finish times and earlier FIFO claims. When a
busy slot overruns its forecast, the queue and the router's recent-send
correction estimate remaining service as half the elapsed time, bounded
between 1 ms and 60 s. Release immediately removes the charge. Unstarted jobs
still use their requested service estimates. Actual elapsed service time
updates an EWMA. With no observations it explicitly says
`bootstrap_60s`. Estimates can be wrong (prompt size, cache hits and batching
matter); the actual queue deadline is enforced independently. `finish_estimate`
adds the advertised wait to cold-load + first-token + decode time. Proxy read
timeouts include the caller's queue allowance as well as the engine allowance.
The queue budget is stripped before forwarding to an engine.

Fleet policy: Flash-Next is offered only by node-g. Removing `flash_next`
from node-a's unit declarations prevents the saturation fallback from
loading another 45-GiB RAM claim there. Other tower LLM units remain declared.
Pi/Jing explicitly request a 100B-or-larger LLM with a speed preference and a
300-second queue budget, rather than silently accepting the tower's 27B unit.


### How soon the caller needs it: `yakgrid_urgency` (2026-12-20)

`yakgrid_urgency` is `interactive` (someone is waiting), `normal` (default) or
`background` (nobody is). It works on `/v1/chat/completions` and `/v1/classifier`.
A full unit serves the most urgent waiter first, FIFO within an urgency.
Background work never takes the last free slot of a unit that runs several at
once, may fill at most half the queue, and counts as normal after 60 s of
waiting, so it is delayed but never starved. Nothing already running is stopped.
State it instead of limiting concurrency in the caller: a caller that holds its
own requests back hides its demand, so a full unit never looks full and no second
copy is loaded. Pair it with `yakgrid_max_wait_s` when a late answer is useless.
On `/v1/classifier`, the questions share this queue budget. Each question receives
the remaining allowance after the queue waits reported by previous questions.
Zero still permits immediate service. Neither control enters the model prompt.
Every answer says how long it queued in `x-arbiter-queue-wait-ms` (the classifier
sums its questions), so a caller metering GPU time can subtract the wait.

Chat, completion, embedding and classifier answers name the fleet host whose engine
produced them in `x-yakgrid-served-by`, also when another node relayed the answer (the
classifier lists every host its questions used). The header is absent when the gateway
cannot know: an older node routed cold may itself have relayed. A caller that must keep
data on certain hosts treats an absent header as a refusal. It names where an answer came
from, after the request was sent; it does not restrict where a request may go. The public
router drops it with every other `x-yakgrid-*` header.

Queue samples report `estimated_wait_s` for normal work, plus
`estimated_background_wait_s` and `estimated_interactive_wait_s`. The router,
the serving node and the route explanation use the caller's estimate. The
background estimate accounts for the reserved slot until promotion at 60 s.
On a three-slot unit with two active requests, a background caller with a
10 s budget can therefore be refused immediately while interactive work
starts at once. Local route offers report the effective capacity and wait.

For a single default Simple Jev question with state, the requester router
checks the exact compiled one-token chat against the same short-text rule as
the serving queue. It considers requests up to 16 KiB on the wire. Rendered
messages, including the repeated rubric and question, must fit 8,192 UTF-8
bytes. The router leaves multiple questions, images, message arrays,
decision heads, non-default templates and unknown request fields on the
ordinary offer. The serving queue always checks its own chat independently.
The request, urgency, deadline and reserve for interactive work are unchanged.

Asynchronous callers enter the same bounded priority queue directly. The
deadline includes all time waiting for a slot. A waiter uses a wake-up event
and a timer for its deadline or promotion, leaving executor threads available
for broker calls. Cancellation removes the ticket before returning. This
prevents an unreported backlog behind a busy executor, where waiting once
began only when a thread became available.

An explicit caller limit also caps retries on broker restarts, degraded
admissions and host memory deferrals. Each broker retry gets the remaining
allowance. Time spent on admission is deducted from the engine queue budget
and reported together with that queue's wait. Immediate capacity still works
with a zero allowance. The configured drain window continues to apply to
loads without an explicit caller limit.

### Optional workload source-turn provenance

The additive workload submission envelope `provenance: {v:1,kind,turn_id}` is
reserved for trusted caller/admin integration context. Operators must explicitly
allow its kind through the caller's `provenance_kinds` principal setting; omitted
means no source grants. Worker/job-reader principals cannot receive these grants.
Never derive this envelope from a user's job payload or tool arguments. The
service stamps the authenticated producer and effective owner and refuses
unknown/forged fields and source-looking advisory labels.

A fixed-owner job-reader can use
`GET /v1/workloads/jobs/changes?source_turn_id=<turn>&updated_since=0&limit=32`.
It cannot select another owner. Existing update/id cursors and byte/row bounds
apply; `source_kind`, `source_turn_id`, `source_principal` and
`current_explanation` are authority observations, not placement instructions.
Absent/expired source identity is unknown, never proof no job ran.

Metadata is at most512bytes/job and expires independently of retained job data:
`limits.provenance_seconds` defaults24hours and cannot exceed7days (minimum60s).
The normal store expiry/idle sweep enforces this; read expiry is immediate.
Current source implementation/rollout status is tracked by OpenSpec
`workload-turn-provenance`; actual live integration proof is required before
calling the cross-repository journey complete.


Explicitly source-granted caller/admin producers can also use the exact-turn
projection with `source_turn_id` and an optional authorized `owner` filter.
Without an owner it defaults to the producer itself; a delegated owner must
match the existing credential prefix. Producer reads additionally restrict the
original submitting principal and currently granted source kinds. Omitting the
exact turn is refused; another producer's jobs are excluded even under the same
delegated owner/turn. Fixed-owner readers remain fixed and cannot add an owner
query. This lets an application reuse its producer credential without minting a
reader credential per account; it does not enable arbitrary history queries.

## Adding a model: ask the broker (MCP)

Any agent adding a model or job type starts at the broker's MCP server, `POST /mcp`
on the cn fleet broker (registered fleet-wide as `yakgrid` by xc-setup
`scripts/yakgrid-mcp-register.sh`). Its tools are `yakgrid_runbook`,
`yakgrid_vocabulary`, `yakgrid_plan_unit` and `yakgrid_match_need`, and the same
reads are plain HTTP: `GET /runbooks/add-model`, `GET /fleet/units/vocabulary`,
`POST /fleet/units/plan`, `POST /fleet/units/match`. All of them are reads; the
change itself lands as tracked host config. The runbook is
`node-py/livestack_node/runbooks/add-model.md`, served from the broker's own
revision, so editing it and redeploying the broker updates every agent.
For a targeted GPU plan the owner broker's active lease set controls
whether a card can be recommended. An observer resolves the configured
named link for the requested host and reads `/yakgrid/device-leases` once
per host per batch. It reads at most four hosts, four concurrent replies
per process and 128 KiB per reply, with a four-second deadline. It uses
no redirects, caller addresses or proxies. A missing answer means
unverified availability. Only admission can grant access.

`YAKGRID_MCP_VIEWS` merges other brokers' `/fleet` (the cn broker seeds only
LLM/embed nodes; image, OCR and speech nodes announce to na). Code:
`node-py/livestack_node/fleet_mcp.py`.

## Thinking off is a parameter, not a routing requirement (2026-12-02)

`enable_thinking: false` does NOT change which unit is chosen. 5c73a1b9 derived a
`thinking_off` requirement from it, and since histo sends it on every call its story writer
got 503 "nothing satisfies ... thinking_off" and its aa_index>=20 calls moved from
inkling_mini to flash_next for ~1.5 h (reverted the same day). What stays: a unit that cannot
stop reasoning (its `thinking_off` dialect only budgets it, as Inkling-2-Mini's does) gets
that budget added to `max_tokens`, named or requirement-routed, so a no-thinking request at
`max_tokens: 40` gets an answer instead of empty `content`. A caller that truly needs a unit
able to stop thinking puts `thinking_off=true` in its requirement (every unit reports the
attribute, `engines.can_think_off`). `thinking_off` is not part of a unit's identity.

## The unit catalog (read-only, fleet placement increment 1, 2026-12-02)

Weights that are not a Hugging Face snapshot, and the weight cache (2026-12-03). A unit
whose files live at a path (a GGUF, a checkpoint directory) declares it as the
`weights_path` attribute.
- **Fetch:** `GET /yakgrid/weights/manifest?root=` lists its files with their sha256, cached
  by size and mtime under `path-manifests/`, and only for units a node on that host serves.
  `POST /yakgrid/units/<id>/fetch` copies them to the same path, every file verified before
  it is installed and matching files kept.
- **Relative paths:** a `weights_path` may be relative to the serving node's working
  directory (polytts declares qwen's checkpoint as `models/<checkpoint>`), which keeps the
  unit's identity the same on every host. The source serves it by `unit_id`, and the receiver
  puts it under the directory of a local node of the same worker kind.
- **Resume, mirrors, and drains:** a cut transfer keeps what arrived (`.incomplete`) and
  resumes with an HTTP Range request. It retries through restarts of either end
  (`LIVESTACK_WEIGHT_FETCH_RETRIES`, `_RETRY_S`), and a later fetch picks up the same prefix.
  A fetch may name nearer copies, `{"from": <the unit's host>, "via": [<mirrors>]}`; they
  are asked first for each file, because every file is checked against the manifest of
  `from`, not trusted from the host that sent it. Weight files a broker is still sending
  hold its drain only for `LIVESTACK_DRAIN_TRANSFER_GRACE_S` (60 s); after that the restart
  goes ahead and the receiver resumes. 2026-12-03: a drain-restart of xc-tower-ubuntu had
  cut zz-leaky's 4.5 GB fetch at 2.1 GB, which then started over at 0.35 MB/s across the
  border, while a byte-identical copy sat on xc-mac-studio a few milliseconds from zz-leaky.
- **The cache:** a fetch that would leave less than `LIVESTACK_WEIGHT_FETCH_MIN_FREE_GB`
  evicts what earlier fetches created here (`weights-fetched.json`), least recently served
  first. It never evicts weights a unit on this host serves, and never anything a fetch did
  not create. When even evicting all of it would not make room, the fetch is refused.

**The load that was wrong pays (2026-12-03).** Over-budget pressure right after a load (the
last unit to arrive on a card that held others, within 300 s) means that load holds more than
it declared. Once past its own residency floor it is shed with `footprint_exceeded` (also a
reservation-ledger event); the units already resident are not evicted to make room for it.
Without such an arrival, pressure is relieved as before (least important first). On zz-leaky
the relief had evicted inkling_mini, serving five histo stories, because a qwen TTS load
declared 8.7 GB and held 8.97 GiB. Note the planner's priority numbers: lower is more
important, and inkling_mini is declared 110 against qwen's 30, so by priority alone
inkling_mini ranked below the TTS unit.

### Live qualifications, 2026-12-03

**FLUX depth on xc-tower-ubuntu (no fetch: the only host with two cards that hold it).**
- **Catalog:** one identity, `c24549533fc776e1`.
- **Ranking (from zz-leaky):** every host with its reason. xc-tower had one card free, the
  others lack a layout with room, and zz-tower0 is reserved.
- **Placement intent:** xc-tower's planner refused it on host RAM, correctly. flash_next
  (priority 110) held a 35.6 GB arena.
- **Served:** a depth-guided request with `yakgrid_wait_s` was admitted when room came,
  loaded FLUX on both cards, and produced a 1024x1024 painting in 319 s.
- **Ledger:** `footprint_discrepancy` for FLUX (held 37.11 GB, footprint 40.24 GB).
- **Found:** a request without the worker credential cost a five-minute load before its
  401. Hence `caller_token_file`.

**Weight fetch to a single card, zz-leaky, which lacked the weights.** The unit is polytts's
`qwen` (`8f61edf540fea36e`), a non-HF unit: `weights_path: models/Qwen3-TTS-12Hz-1.7B-Base`,
relative to the polytts directory.
1. **Rank before the fetch:** zz-leaky "has room (1 card) but serves no node for it".
2. **First cache entry:** an HF fetch of PaddleOCR-VL to zz-leaky (1.93 GB, 11 blobs
   verified, 706 s) went into the fetch ledger.
3. **LRU eviction:** fetching qwen, with a temporary `LIVESTACK_WEIGHT_FETCH_MIN_FREE_GB`,
   evicted the PaddleOCR-VL copy, least recently served, and the relative path resolved to
   zz-leaky's own `~/polytts/models/...`.
4. **Cut, then resumed from a mirror:** a drain-restart of the source broker cut that
   transfer at 2.1 of 4.5 GB (0.35 MB/s across the border); the sha256 check refused the
   partial file. Re-run with resume and `via: [xc-mac-studio]`, which holds a byte-identical
   copy (same sha256 of the 3.86 GB `model.safetensors`): 32 files kept, 8 fetched, 1.25 GB
   in 154 s, mostly from the mirror.
5. **Offered:** after a broker-run restart of zz-leaky's polytts, the provider's probe
   declared qwen in full, and the node offered it although its config listed only voxcpm.
   The catalog then had zz-leaky serving it.
6. **Placed and loaded:** the intent was placed and loaded on zz-leaky in 7 s.
7. **First serve:** ran out of memory. qwen held 8.97 GiB against a declared 8.7 GB, granted
   with 0.8 GiB to spare beside inkling_mini. The broker evicted inkling_mini to relieve the
   card.
8. **Served:** the next request was served, 5.2 s of 24 kHz speech in 8.7 s.
9. **Ledger:** `footprint` 8.70 -> 10.50 GB after polytts raised its declaration.
10. **Fixed along the way:**
    - Resumable fetches with mirrors.
    - Transfers hold a drain 60 s at most.
    - Single-card nodes measure what they hold; they measured nothing before, which is
      why the footprint was not learned.
    - A probe may add a unit its config does not list.
    - A fetch records its path when it starts.
11. **Copy left in place:** the fetched qwen copy stays; zz-leaky has 670 GB free.

Units can be declared (2026-12-03, openspec 3.1).
- **Endpoint:** `POST /yakgrid/units {names, attributes (with class), engine, engine_rev,
  footprint, max_devices, launch, requires_host}` on any broker, the fleet broker included
  (which keeps a catalog of declared units). A declared unit is listed with `served_by`
  empty until a node serves it; it then merges with what nodes report.
- **Import:** `python -m livestack_node.unit_catalog --import <process-node config>...
  --broker URL` declares the units of existing config files, with their launch recipes.

A process node can be generated from a catalog row (2026-12-03, `catalog_node.py`).
Process nodes report how they start their worker (`launch` in their residence: argv, cwd,
worker port, env without credential-like names, probe and timeouts), and the catalog keeps
it per serving node. `python -m livestack_node.catalog_node <unit_id> --host-id <h> --out
<cfg.json>` then writes a node config for this host. The unit row comes from the catalog
(identity, largest footprint, per-layout figures), and the recipe from a node on this host
or any node whose interpreter and working directory exist here. Otherwise it refuses and
names the missing paths: install the engine and fetch the weights first. Credentials are not
copied.

A host's unit files are generated from the catalog (2026-12-03, openspec 3.5).
- **What nodes report:** a process node reports its whole config as its recipe, minus who
  and where it is and env values with credential-like names. yakgrid-llm reports its unit
  rows.
- **Generate:** `python -m livestack_node.catalog_node --host-id <h> --host-files --out
  <dir>` writes every process-node config (`node-<port>.json`) and `llm-units.json` from
  the catalog.
- **Check:** `--check <config dir>` compares them with the files in place.
- **Switch over:** a host whose check is clean switches to the generated files, and its
  files are no longer edited by hand. A credential has to live in a file the config names
  (`*_token_file`), not in `env`, or the config cannot be regenerated.

Speech units are in it since 2026-12-03. polytts's and polyasr's units carried no
attributes, so the catalog, placement and the vocabulary did not list them. Each provider
now declares them once, at the source: polytts `engines.py` `UNIT_ATTRIBUTES` (`class:
speech`, `task: text_to_speech`, `family: <engine>`), polyasr `yakgrid_units.py` (`class:
speech`, `task: speech_to_text | forced_alignment | speaker_diarization`). A provider that
attaches directly passes them to its `ManagedUnit`s. A process-node facade gets them from
its `units_probe`, which may print rows `{kind, attributes}` (`python engines.py --declare`,
`python yakgrid_units.py`). It merges them into the config's rows, with the config's own
keys winning.

`GET /yakgrid/units` on a host broker lists every unit its nodes serve, once per unit by
what it IS (`unit_catalog.identity_of`: attributes minus per-node capacity and derived
capabilities, plus engine and engine revision; `unit_id` is its hash), with the names it is
served under, where, and the largest footprint seen (and per-layout figures).
`?scope=fleet` merges every linked host broker's catalog (`LIVESTACK_LINK_PEERS`); hosts it
could not reach are listed. Kept in `~/.cache/livestack/unit-catalog-<host>.json`, so a unit
stays listed while its node is down. Nothing reads it to place a unit: placement on a new
host waits for the ranker and its refusals (openspec yakgrid-fleet-units-measured-footprints-drain).

`GET /yakgrid/capacity` (increment 2, read-only) is each host's advert: per card its
capacity, reserve, what placed units hold, what the ledger holds outside the plan, the
foreign tenant, what is free, residents and lease state; the host's free RAM and reserve;
the engines its nodes run. Read from the last plan's snapshot (`as_of`), so it costs no
probe. `?scope=fleet` adds every linked host broker's advert.

`GET /yakgrid/placement?unit_id=<id>` (increment 3) ranks every fleet host for a catalog
unit as a DRY RUN: hosts that could take it now, by fetch + load + distance in seconds
(a host already serving it fetches nothing; measured load times where known), and every
other host with why not (no engine, no card its broker places on, no layout with room for
the unit's figure for that layout, not enough host RAM). It asks no host to evict and
places nothing; placement intents and the host's own refusals come next.

A host fits only if a node there already serves the unit (2026-12-03). A host with room but
no node for the unit gets `room: true` and its cost with a fetch, not a fit. A process unit
names no engine, so before this the engine check never refused it: a three-host dry run
from zz-leaky (2026-12-03, 488 rankings over 4.3 h) ranked xc-mac-studio's MLX card first
for CUDA perception units, and zz-leaky, which serves none of them, first for sensenova
16 times. Among hosts that serve a unit, the record's choices held: inkling_mini went to
zz-whitby or zz-leaky (both serve it), FLUX and flash_next only ever to xc-tower-ubuntu,
the one host that serves them. So placement could not have avoided their swaps there: that
needs their weights and a node on a second host. First real placement, by hand, the same
day: `POST /yakgrid/units/<inkling_mini_long>/place` on zz-leaky, granted, loaded (29.8 GB)
and served a request.

A card kept for someone's work is never room (2026-12-03). The same dry run, after that fix,
matched drama3 to zz-tower0, whose polytts node serves it on the 3090 the histo reader
trains on between rounds. The ranker now refuses a card under a live exclusive lease (the
advert carries `leased_by`) and a card in the fleet reservations,
`LIVESTACK_FLEET_RESERVATIONS_FILE` (default `/etc/livestack/fleet-reservations.json`,
`{"<device>": {"owner": "<who>", "for": "<what>"}}`; source xc-setup
`config/yakgrid/fleet-reservations.json`, synced with the fleet broker list). The file is
read by the RANKING broker, so it holds for a host whose own broker predates it. A host
whose every card is kept reads `room: false`, `why_not: reserved_for_<owner>`. The node
there still serves when the owner asks it directly; only placement leaves the card alone.

Placement intents (increment 4): `POST /yakgrid/units/<id>/place` asks THIS host's planner
to make the unit resident; it is granted or refused with the planner's own reason, and a
host that does not serve the unit (its weights are not there) refuses. `POST
/yakgrid/placement/place {"unit_id"}` ranks the fleet and sends the intent to each fitting
host in order until one takes it, but only with `LIVESTACK_FLEET_PLACEMENT=on`; otherwise
(the default) it returns the ranking and places nothing.

Which hosts a fleet view sees (2026-12-03): every linked broker in `LIVESTACK_LINK_PEERS`
plus one fleet list shared by all hosts, `LIVESTACK_FLEET_BROKERS_FILE` (default
`/etc/livestack/fleet-brokers`, `host_id=url` lines; the source is xc-setup
`config/yakgrid/fleet-brokers`, copied out by `scripts/yakgrid-fleet-brokers-sync.sh`).
The file is re-read when it changes and a broker skips its own line, so a host joins by one
line and a sync, with no restart. Per-host link lists went stale: xc-tower-ubuntu linked only
zz-tower0 and xc-mac-studio, both on builds without the fleet endpoints, and a 5.6 h
placement dry run from it ranked xc-tower-ubuntu against itself alone. A linked broker a
view cannot see through is now a named gap in that view's `unreachable` (`"gap":
"old-build"` on HTTP 404, otherwise `"unreachable"`), logged once per host as
`[fleet] view gap`, so a partial view never reads as the whole fleet.

## Raw GPU time, asked for by need (2026-12-19)

A program of your own (training, an experiment) that needs a GPU states what it needs and
YakGrid chooses the card. Do not name a host or a card:

    python -m livestack_node.gpu_run --owner <who> --vram-gib 22 --ram-gib 16 --disk-gib 50 \
        --path '~/histo/.cache/unified/r11' --max-seconds 36000 --workdir '~/histo' -- <command>

`--plan` prints the ranking and runs nothing. `POST /yakgrid/gpu/plan {owner, need}` is the
same answer over HTTP: every card, best first, with `why_not` and what it would evict. The
order: a card reserved for this owner; one that needs no eviction; one whose models stay
resident on another host. A model's only resident copy is never evicted for a raw job: the
job waits (an idle model unloads by itself). Ties go to the tightest fit. Needs: `vram_gib`, `ram_gib`, `disk_gib`, `cpus`, `os`
(linux unless stated), `arch`, `paths`. A fact a host does not report refuses that host by
name; an old broker build therefore drops out of every plan until it is upgraded.

The job starts on the chosen host as a transient user unit under `fenced_exclusive_run`,
so the lease, drain, heartbeat and warm fence are unchanged. A card lost to someone else
between the plan and the lease sends the job to the next one, with its whole standard input again. Code and data are the caller's:
`--path` limits the choice to hosts that already have them; `--before CMD` runs on your machine once
a card is chosen and before it is leased (`YAKGRID_HOST`, `YAKGRID_ADDRESS`), to copy code and build its
environment without holding a card; `--after CMD` fetches results. It may run again for another host,
so make it repeatable. `--broker` is not needed: this machine's broker is asked first, then those in
`/etc/livestack/fleet-brokers`. One card per job, and the
program sees only that card (`CUDA_VISIBLE_DEVICES` is its UUID), as device 0.

Why: on 2026-12-19 a training run named zz-whitby's card and took it, for up to 10 hours,
from the model answering every Benchday classifier call; no other card was considered.
`exclusive_run --device-id` (below) remains the mechanism, not the interface.

**A small program shares its card (`--share`, 2026-12-29).** A browser check needs 3 GiB, yet
it took an exclusive lease. Behind a model that is always busy the lease stayed `draining` for
120 s, ended in a timeout and fenced the card for everyone else meanwhile (a busy tenant's own
admissions pass a drain, so the model never fell idle: 36 of the last 40 leases on zz-leaky).
With `--share` the job claims only `--vram-gib` (`POST /yakgrid/gpu/share`) beside whatever is
resident. Nothing is evicted, drained or waited for; no room is a refusal with the figures. The
claim is held in the reservation ledger, so no model load spends it, and an exclusive job waits
for it. It lapses 120 s after its last heartbeat, and a restarted broker takes it up again from
the next one. The figure is the caller's word: memory used beyond it reads as foreign, never as
free. The order is an idle card, then one whose models are idle, then one with a model at work.
The runner's last line names the models that worked on the card meanwhile (`beside_busy`), since
a busy neighbour makes a real-time measurement worse. A host on an older release gives such a
job a whole card.

**A capability is proved, not read from a path (`--capability NAME --proof CMD`, 2026-12-29).**
`/usr/bin/chromium` existing made zz-joe eligible for a browser check that could not run there.
Now a card with no result for NAME runs CMD on itself first, under the job's own lease, and the
job goes elsewhere if it fails. Each host keeps the results per card
(`~/.cache/livestack/capabilities.json`, reported by `/yakgrid/gpu/facts`). A changed driver or
program (`--proof-of`) voids them, a failure is tried again after an hour, and a host whose
release cannot report results is refused by name.

### Shared, quiet or whole card (2026-12-29)

| The program | Ask for |
| --- | --- |
| Only needs its memory; slower is fine | `--share` |
| Is measured against the clock: playback, latency, a benchmark | `--share --quiet` |
| Needs most of the card, or must never be slowed | neither: a whole card, possibly after an hour or more |

A quiet run shares a card and checks that nobody else computes hard on it. The driver reports use per process; what does not
descend from the job (or carry its environment) is a neighbour. The job's own load never counts against it.

1. The leased card is watched for 5 s before the program (and before its `--proof`). A busy one is given back and left for 2 minutes.
2. A 5 s mean above `--quiet-limit` (20 % of the card) marks the run disturbed. A 20 s mean (`--quiet-patience`) above it stops
   the program at once and the next card is tried. The disturbing card is left alone for 10 minutes.
3. A whole card is asked for after three disturbed runs, or once half of `--wait-seconds` has gone.
4. `--passed-if CMD` judges the program's stdout on the caller's machine (without it, exit 0 passes). A pass counts beside any
   neighbour. A failure counts from a quiet card; from any other the program runs again elsewhere, so it must be repeatable.

stdout appears once the run that counts has ended. The exit status is that program's own; 75 means there is no result. The last
line of stderr says what was seen, with each attempt and the neighbours' load over time (`course`):

    {"state": "quiet-verdict", "verdict": "quiet", "status": 0, "passed": true, "device": "...", "neighbours_worst": 7.2, ...}

`disturbed`: a neighbour exceeded the limit. `unknown`: the driver did not say whose load it was. `not-run`: no card was given.

**Limits.** Quiet is observed, not guaranteed: a neighbour may start at any moment, and a burst that does not lift a 5 s mean above
the limit goes unreported. Only GPU computing is watched, not the PCIe bus, the CPU, the disk or the network. Drivers 550, 580 and
595 report per process. zz-dragon (RTX 4080, 620.85.02) does not, so a run there is `unknown`: a pass counts, a failure is tried
elsewhere. The figures of a host are read inside the job, so the monitor is sent with it and no broker needs a new release.

**Not proved on real cards (2026-12-29).** Reading the figures per process was checked on real hosts. The complete quiet run was not: its
only real run was called off before it gave a verdict. A busy card given back, a program stopped midway, the move to another card, the
whole card at the end and a job told apart from its neighbours by its processes have been seen in unit tests only. No program uses `--quiet`
yet. Watch the first real run, and check its verdict line, before relying on it.

The default limit rests on up to five minutes of natural load on zz-whitby, xc-tower-ubuntu and zz-joe, and a few seconds on zz-leaky. How
much of a neighbour a program really tolerates was not measured, so set the limit for yours. A resident model serving small requests used 6 to 12 %, FLUX painting
and a training job 30 to 97 %. FLUX paused for about 20 s now and then, which is why a look before the start is not enough.

A refused model load names each card's reason first (`leased by <owner> (draining), and
qwen4_35b busy`), also for units that need host RAM; MiniMax H3 used to get the bare phrase.

## Host RAM and cores, asked for by need (2026-12-25)

A heavy program with no GPU in it (a build, a bake, a type check) states its need the same way:

    python -m livestack_node.host_run --owner <who> --ram-gib 24 --cpus 8 --path '~/repo' \
        --max-seconds 7200 --workdir '~/repo' -- <command>

`--plan` prints the ranking. The hosts are those in `/etc/livestack/fleet-brokers`; the ones that fit are tried
emptiest first. On the host the need is an `attempt` entry in the RAM ledger, so model loads and workload attempts
leave that room alone, and it is the program's own ceiling (`MemoryMax`, no swap, `CPUQuota`). Cores count as free only
if neither the load nor another host run's claim uses them. Losing the connection stops the program. `host_run` sends
its holder (`host_hold.py`) along, so a host needs no new release, only a broker with `/yakgrid/gpu/facts`.

Why: on 2026-12-25 six film builds and three type checks ran on the box they were typed on, zz-tower2, and swapped it
until Benchday was unreachable, while zz-leaky had 90 GB and 30 cores idle and there was no way to ask for them.

## Exclusive runs (ported from the zz-tower0 broker build, 2026-12-02)

`python -m livestack_node.exclusive_run --device-id <card> --owner <who> -- <command>` takes
an exclusive device lease (kindless `/admit` with `exclusive_device`), waits for YakGrid to
drain the card, runs the command in its own process group with `YAKGRID_DEVICE_LEASE_ID`,
heartbeats the lease (`heartbeat_renewal`: transport failures retried only within the last
acknowledged lifetime), stops the group before releasing, and cancels a request still
draining (`POST /device-requests/<id>/cancel`, durable). `fenced_exclusive_run` adds a
per-card flock (`warm_gate`) that a provider facade's model startup takes shared
(`process_node_warm_fence` wraps `ProcessNode.warm`), so CPU model loading cannot race an
exclusive job; `/status` lists active `device_leases` for it. histo training on zz-tower0
runs this way; the code had lived only in an uncommitted worktree there.

Weight fetch (increment 5, OFF by default): with `LIVESTACK_WEIGHT_FETCH=on` on both hosts,
`POST /yakgrid/units/<id>/fetch {"from": "<linked host>"}` copies the unit's Hugging Face
snapshot (its `model` attribute at its `revision`, else the source's `refs/main`) from that
host's cache into this host's, in the same layout, verifying each blob against its content
name (sha256 for LFS files, git blob sha1 for small ones) before installing it. Refused when
it would leave less than `LIVESTACK_WEIGHT_FETCH_MIN_FREE_GB` (20) of disk. `GET` the same path
for progress. Nothing fetches on its own.
