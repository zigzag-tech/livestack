# Design

## Durable state and its owners

| State | Owner process | Store | Crosses boundaries as |
|---|---|---|---|
| Fleet unit catalog (unit identity, needs, weights address, footprint prior, host requirements) | fleet broker (`fleetd`) | `~/.local/state/livestack/units/catalog.jsonl`, versioned; one row per unit identity | `unit_id` = sha256 of the canonical identity (model, revision, quantization, engine, engine revision, task attributes) |
| Placement intent (unit X should be resident on host H) | fleet broker | in memory, rebuilt from demand; recorded in the decision ledger | `POST /harmony/units/{unit_id}/place` to H's host broker |
| Running node for a placed unit | host broker of H | process-node config generated under `~/.local/state/livestack/nodes/` | the node's `node_id` = `host:unit_id` |
| Weight cache | host broker of H | `~/.cache/livestack/weights/<sha256>/`, bounded by `LIVESTACK_WEIGHTS_MAX_GB`, LRU | content address in the catalog; fetched from the CAS store (`storage-cas`, OSS) |
| Measured footprints | host broker of the host that measured | `~/.local/state/livestack/footprints.jsonl`: unit_id, shape, per-card VRAM peak, host RAM peak, pinned bytes, load seconds, samples, at | pushed to the fleet broker with the residence report; the catalog keeps the fleet-wide max per shape |
| Reservation ledger | host broker | in memory (`reservations.py`) | `GET /harmony/ledger` |
| Drain operations | host broker | `~/.local/state/livestack/drains.sqlite3` (same shape as `device-exclusivity.sqlite3`) | `drain_id` |

## 1. Fleet-level unit placement

- A unit is declared once: `POST /harmony/units` on the fleet broker with its needs, a
  weights content address, a footprint prior (optional), host requirements (cards,
  card memory, engine, region), and economics (priority, min residency). The existing
  per-host JSON files are imported once into the catalog and then generated from it.
- Hosts advertise capacity, not units: cards (with the reservation ledger's free and
  foreign figures), RAM, weight-cache contents, engines installed.
- The fleet broker's ranker (`fleet_rank.py`, `placement/v1`) picks a host for unmet
  demand: cost = weight fetch time (zero if cached) + load time (measured) + eviction
  cost on that host (the host broker's own cost model, asked, not re-derived) + network
  distance to the demand. It sends a placement intent; the host broker plans the cards
  with the planner it has today. The host broker may refuse (its ledger says no room
  within the budget); the fleet broker tries the next host.
- Weights are fetched on demand by the host broker into the cache before the load
  reserves cards (fetch is not a reservation; it holds disk only). A fetch failure is a
  refusal with a reason, not a degraded grant.
- A generic process node (`process_node.py`) runs any catalog unit whose engine is
  installed; its config is generated from the catalog row.

## 2. Measured footprints

- Every load is measured by the process that starts it: per-card VRAM from the driver's
  per-process accounting (NVML `nvmlDeviceGetComputeRunningProcesses` for the worker's
  process tree), host RAM as the cgroup's `memory.peak` (resident + swap), pinned bytes
  from `/proc/<pid>/status` `VmPin`/`VmLck`, and load seconds (dispatch to resident).
  The peak during the first served request is recorded separately (activation).
- Key: `(unit_id, shape)`, shape = card count and the grant per card rounded to 1 GiB.
  A split unit's per-card figures are kept per position (primary, others), so the
  planner can place a split without the worker's margins being guessed.
- The planner's `Unit.footprint` is the measured value when one exists for the shape
  (source `measured`), else the catalog prior (source `declared`). A refusal's stated
  need (`GrantTooSmall.needs`) is recorded as a measurement of the shape it was refused
  on. Measured values only grow on a new sample within a window (max of the last N),
  and decay after N loads below them, so a leak or a one-off spike does not pin a unit
  forever.
- The reservation ledger raises a discrepancy event whenever a resident unit's
  measured hold differs from its footprint by more than the tolerance.
- `measure.py` and the activation store become one implementation of the meter
  (in-process nodes); the per-node `needs-*.json` file from 2026-12-02 is migrated
  into the footprint store and removed.

## 3. Drain and restart

- `POST /harmony/drain {scope, action, deadline_s, reason}` → `drain_id`. Scope: a
  node, a unit, a card, or `broker`. Action: `restart`, `switch-release` (with the
  release path or drop-in name), `stop`.
- States: `fencing` (new admissions for the scope are deferred with the drain's reason;
  callers with budgets wait or route elsewhere) → `draining` (in-flight requests and the
  batch already queued finish; no new batch starts) → `acting` → `verifying` (health,
  residence, and one probe request if the unit was resident) → `done` | `failed` |
  `timeout`. A drain past its deadline does not act; it reports what blocked it.
- Before acting, Harmony notifies the owners of in-flight and queued work (the
  `X-Harmony-Owner` header names them; benchday agents get a mailbox message) and
  waits a short notice period unless the scope is idle.
- The broker drains itself by handing its in-memory ledger to its successor: reservations
  and releasing evictions are written to the drain record and reloaded on start.
- Release switches are drop-in files the drain writes and rolls back on failed
  verification; the machine-config repo (`xc-setup/config/machines/<host>/`) remains
  the record, updated by the agent that requested the drain.
- `safe_restart.py` becomes a client of this endpoint.

## Risks

- A fleet-placed unit on a host the owner did not intend (licensing, data locality):
  host requirements and a per-unit host allow-list in the catalog.
- Weight fetches of 30-70 GB over the mesh: placement cost includes fetch time; the
  cache keeps hot units; a unit can be pinned to hosts that already hold it.
- Measurement on shared cards: per-process accounting attributes memory correctly;
  the cgroup peak needs one cgroup per worker (already required, `require_cgroup`).
