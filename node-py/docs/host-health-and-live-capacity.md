# Host health vs live capacity

Two facts about a machine, kept apart on purpose:

| | Capacity | Health |
| --- | --- | --- |
| What | RAM/VRAM/CPU the host has **now** | whether the host may take **new** work at all |
| Source | measured: the worker's `host` block (MemTotal, MemAvailable, PSI, tenants, `boot_id`), hostd's meters | an owner's verdict (e.g. a memory test) |
| Changes when | every heartbeat, every boot, every DIMM swap | only when the owner says so |
| Who writes it | nobody by hand; no inventory table | the owner (or a forced admin) |

**A capacity report never clears a health hold.** That is the rule this page exists for. It came
from node-h (2026-11-14 onward). Its non-ECC DIMMs flipped bit 60, the sticks were swapped one at a
time, and every swap changed the RAM it measured. A hold that a bigger report, a reboot or a 24 h
drain TTL could lift would put builds, E2E runs and model weights onto memory that corrupts them
silently.

## Workload authority (CPU work; what ZZOPS schedules through)

ZZOPS has no hardware table. It submits jobs with `need`/`admit` and the authority places them.
Both rules below are therefore enforced in `workloads/placement.py`, and ZZOPS needs no change.

### Live capacity

- A worker with no `capacity` in its config offers the measured machine. `capacity` is an optional
  operator ceiling, never a typed-in RAM size.
- Memory is charged from the freshest `host` block. A report older than `fresh_seconds` (60 s)
  offers nothing (`worker_stale`), so an offline host takes no new placements.
- `host.boot_id` (optional, from `/proc/sys/kernel/random/boot_id`): a report from an older boot
  than the host's newest is refused with `host_capacity_stale` and is never used as the host
  view. It is resubmitted on the worker's next report under the new boot. A report without
  `boot_id` (an older worker release, mid-roll) is not judged. **Roll the authority
  before workers.** An authority without this change rejects a `host` block carrying `boot_id` as
  `invalid host report`.
- A shrink stops new placements (`memory_insufficient`). Running attempts are never killed by a
  report.

### Handler capacity (`GET /v1/workloads/handlers/<handler>/capacity`)

A caller sizing its in-flight work (ZZOPS's dispatch cap) asks this route. It returns:

- `ready_workers`: **seats**. Ready, fresh (`fresh_seconds`), undrained workers that serve the
  handler. Unchanged meaning, kept for compatibility.
- `admissible`: **jobs those seats could run at once now**. Callers should prefer it. It is the
  handler's running attempts plus the jobs admissible now, summed over physical hosts, and never
  more than `ready_workers`.
- `admissible_now`: jobs that can **start now** (the simulated part of `admissible`, excluding running
  jobs). The explicit headroom figure.
- `hosts`: per host `seats`, `running`, `admissible_now`, `admissible` and `refused` (`{code: count}`,
  the same codes placement records, e.g. `memory_insufficient`, `host_pressure`, `worker_busy`).
- `shapes`: bounded list (at most `MAX_SHAPES` = 8) of the simulated job shapes, each with `selector`,
  `need`, `weight` (occurrences in the recent window) and its simulated `admissible_now`.
- `charge`: the `admit` vector and `memory_claim_bytes` of the primary (most frequent) shape. `basis`
  says where the charge and shapes came from.

`workloads/capacity.py` computes `admissible` by replaying admission over the ledger `place` builds
(`placement._ledger`). It uses the same charge (`admission_charge`), the same fit test
(`resource_refusal`: pressure, measured memory less reserve, running claims and model-server peaks,
disk, then the other dimensions), and the same per-host debit after each simulated admission. A second
seat on a host therefore sees the first one's claim. Nothing is written.

- Shapes come from the handler's **latest 64 jobs** (`SHAPE_WINDOW_JOBS`), grouped by `(selector, need,
  admit)`, most frequent first, capped at `MAX_SHAPES` (8). Charges come through `need`/`admit` and
  the learned peaks. Shapes are replayed **round-robin** (rotated start each cycle, at most one
  simulated job per shape per cycle) against one shared ledger, so a narrow-selector shape that fits
  nowhere never hides capacity that another shape can use. Running attempts are counted once per
  worker up front. With one shape on record the replay equals the original latest-job pass, including
  `basis`, `charge` and `hosts[].refused`. With several shapes, `hosts[].refused` reports the primary
  (most frequent) shape's refusals on workers neither running nor simulated.
- With no job on record there is no declared need: placement charges an undeclared dimension nothing
  (it has no default vector), so each idle eligible seat counts as one job, and `basis` says so.
- It does not model queued jobs' priority holds, release pins, environment affinity or failure
  avoidance. Those belong to a particular job, not to capacity.
- An error is an error (an HTTP failure). The route never answers "unlimited".

This was built because of node-g on 2026-11-19. It offered 7 idle `benchday.e2e.full.v1` seats
while `yakgrid-llm` held about 57 of 60 GB at peak, and it took none of an 8-shard run. Its
`admissible` is 0. Shape-mix replay was added after 2026-12-28: two narrow-selector
(`native_performance`) jobs made `_template()` pick that label set, so `admissible` fell to 2 on 15
ready seats while 7 `zz-whitby` seats sat idle (`capability_absent`) and 43 branch gates queued.
Tests: `tests/test_workload_admissible_capacity.py`, including the positive controls that place real
jobs and check they start as predicted.

### Durable host hold (`host_health` table)

```bash
python3 -m livestack_node.workloads.cli --config <caller/admin config> \
    host-hold node-h --owner memory-test --reason "bit-60 flips; verdict open"
python3 -m livestack_node.workloads.cli ... host-health
python3 -m livestack_node.workloads.cli ... host-release node-h --owner memory-test --reason "all-four soak clean"
```

The HTTP routes are `POST /v1/workloads/hosts/<host>/health/hold|release` and
`GET /v1/workloads/hosts[/<host>]/health`.

- Keyed by the principals' physical `host`, so every identity on the machine is withheld, including
  identities not registered yet.
- No expiry. `register` (any RAM, any boot), the claims tick and an authority restart leave it
  alone.
- Releasing as an owner other than the holder needs `force` (admin only). The `rollout` principal
  may hold but never release.
- Placement refuses with `host_health_held by <owner>: <reason>`. `claims.draining` includes the
  host's workers, so assignment, `handler_capacity` and the roster (`ineligible_reasons`) all see
  the hold.

## YakGrid model placement (hostd + process-node facades)

`/etc/yakgrid/host-health.json` (override with `LIVESTACK_HOST_HEALTH_FILE`):

```json
{"state": "held", "owner": "memory-test", "reason": "bit-60 flips; verdict open"}
```

- If the file is absent, or says `"state": "eligible"`, the host is eligible. If it says `held`, or
  is **unreadable or malformed, the host is held** (fail closed).
- hostd reads it on every plan (cached on mtime/size). While the host is held, every local device is
  treated like a held device: never a placement, eviction or warm target. Measured VRAM/RAM does not
  matter. Hosted backends are not this host's memory and are kept. Resident units are not evicted.
- A facade (`process_node.py`) reads the same file per call. While the host is held its capability
  reports `ready: false` with `detail: "host health held: …"`, and `warm`/`begin` return 503. Fleet
  brokers and the hub therefore stop routing to it. Without this, node-h's speech nodes stayed
  `ready` in the NA fleet view and took a live dictation session on 2026-11-17.
- `/status.host_health` and `/fleet.vantage_host_health` show it.
- Writing or removing the file takes effect without a restart, **once hostd and the facades run a
  release with this change**. An older release ignores the file.

## A GPU is swapped, removed or added

A device id is `<machine>/<sha256(gpu uuid)[:8]>`: it names one physical card. At start, hostd and
the process-node facades check the cards their configuration names against the ones that are here
(`gpu_identity.py`). Reboot, or restart both, after changing a card; no configuration edit is needed
on a host with one card.

| What is found | What happens |
|---|---|
| the configured card | as configured |
| another card, the only one | used under its own id; one log line names both. The worker's environment follows. Holds, leases and measured footprints stay with the old id |
| other cards, more than one | nothing is guessed: that node offers nothing, and its log line lists the cards found |
| no NVIDIA card on the PCI bus | the node starts as `<machine>/no-gpu` with no units and `ready: false`; hostd drops the card. nvidia-smi is not run again |
| a card on the bus, but nvidia-smi fails, hangs or does not list it | **not** "no card": GPU admission is refused (`NVIDIA driver cannot be read`), and it is asked again every 30 s |

- hostd plans on no id of its own machine whose card is absent, whichever node or release reports it.
  `/status.local_gpus` shows what it found. A fleet broker (`observe`) does not check: it trusts the
  nodes, so a node on an older release still shows its old card there.
- A host health hold is separate and stays until a person clears the file.
- `"device_candidates": "auto"` needs no card id at all, on any number of cards. A listed set of
  candidates is used as written.
- `LIVESTACK_VRAM_GB` is only the size assumed for a card nobody measures.

## Tests

- `tests/test_workload_host_health_capacity.py`: RAM increase and decrease, stale heartbeat,
  reboot (stale-boot report), a held host surviving capacity growth, reboots and three days of claims
  ticks, owner-only release, other hosts untouched, a two-thread assignment race, and HTTP end to end
  (a revised RAM report alone changes admission; a hold covers an unregistered worker).
- `tests/test_host_health_gate.py`: fail-closed file rules, the facade copy agreeing with the
  canonical reader, hostd placing nothing and evicting nothing while held, release without a restart,
  measured capacity never reading as health, and the facade reporting `ready: false`.
- `tests/test_gpu_identity.py`: swapped, removed, unreadable, unchanged and multiple cards.
