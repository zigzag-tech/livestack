# Tasks

## 1. Measured footprints (first: everything else plans with them)

- [ ] 1.1 `footprints.py`: the store (append-only JSONL, bounded), key `(unit_id, shape)`, grow/decay rule. Tests: `test_footprints.py` (store bounds, decay, corrupt rows ignored). Ledger: a `footprint` record per new sample.
- [x] 1.2 (done 2026-12-02: per-card VRAM from the driver; host RAM as the worker's RESIDENT peak from its cgroup (memory.stat anon+shmem, no swap, no page cache) or its process tree; pinned bytes (VmPin/VmLck); peaks kept per card layout in `needs-<node>.json`; `test_measured_footprint.py`, `test_process_node_host_ram.py`. Load seconds are measured by the broker instead (`load-times-<host>.json`).) Process-node meter: per-card VRAM via NVML per-process, cgroup `memory.peak`, `VmPin`, load seconds; report in `/livestack/residence` as `measured`. Tests: `test_process_node_measure.py` with a scripted NVML and cgroup tree.
- [x] 1.3 (done 2026-12-02: `Unit.footprint_by_cards` from the node's `footprint_by_cards`, used per layout by the planner (`_admission_need(unit, cards)`); a commit gates on host RAM once the figure is `measured-resident`; `test_measured_layouts.py`.) Broker: measured footprint replaces the declared one per shape; `GrantTooSmall.needs` recorded as a sample; migrate `needs-*.json`. Tests: `test_hostbroker_measured.py`, the 2026-12-02 FLUX case (38 GB declared, 43 GB measured). Ledger: candidate rows name the footprint source.
- [ ] 1.4 Reservation ledger discrepancy event when a resident unit's hold differs from its footprint. Tests in `test_reservation_ledger.py`.

## 2. Drain and restart

- [ ] 2.1 (scope `broker` built 2026-12-02 in hostd: `POST /harmony/drain`, `GET`/`DELETE /harmony/drain/{id}`, `GET /harmony/admissions`; new admissions fenced with `retry_after_s`, which the process node and harmony-llm honour; `safe_restart.py --broker` drains before restarting; `test_harmony_drain.py`. Not yet durable, no node/unit/card scopes, no owner notification.) `drains.py`: durable drain records and states; `POST /harmony/drain`, `GET /harmony/drain/{id}`. Tests: `test_drains.py` (state machine, restart recovery, deadline).
- [ ] 2.2 Fencing in admission (deferred with the drain's reason) and batch-aware draining. Tests: planner and hostd tests for fenced scopes. Ledger: defer records carry `drain_id`.
- [ ] 2.3 Actions: restart a node, switch a release drop-in with rollback, stop; verification probe. Tests with a fake systemd runner.
- [ ] 2.4 Owner notification (owner header, benchday mailbox hook) and broker self-drain with ledger handoff. Tests: `test_drains_notify.py`, `test_broker_handoff.py`.
- [ ] 2.5 `safe_restart.py` calls the drain endpoint; HARMONY.md replaces "restart only through safe_restart.py" with the drain operation.

## 3. Fleet-level unit placement

- [ ] 3.1 (increment 1, 2026-12-02: a READ-ONLY catalog built from what nodes report, per host broker, `GET /harmony/units[?scope=fleet]` merging linked host brokers; persisted in `unit-catalog-<host>.json`; `unit_catalog.py`, `test_unit_catalog.py`. Not yet: declaring units, the fleet broker's own copy, import of per-host unit files.) Catalog store and `POST/GET /harmony/units` on the fleet broker; import existing per-host unit files. Tests: `test_unit_catalog.py`. Ledger: a record per catalog change.
- [ ] 3.2 (increment 2, 2026-12-02: READ-ONLY `GET /harmony/capacity[?scope=fleet]` from the last plan's snapshot: per card capacity/reserved/placed/held/foreign/free/residents/lease, host RAM, engines; `test_capacity_advert.py`. Not yet: weight-cache contents.) Host capacity advertisement (cards with ledger free/foreign, RAM, weight cache, engines). Tests: `test_host_advert.py`.
- [ ] 3.3 (increment 3, 2026-12-02: the ranker as a DRY RUN, `GET /harmony/placement?unit_id=` on a host broker: every fleet host ranked by fetch + load + distance seconds over what is free now, or refused with why (no engine, no placeable card, no layout with room, no host RAM); `fleet_placement.py`, `test_fleet_placement_dry_run.py`. Not yet: placement intents, the host's own refusal, ledger records of placements.) Fleet ranker for unit placement and the placement intent API on host brokers, with refusal and retry on the next host. Tests: `test_fleet_unit_placement.py` (cost terms, refusal path). Ledger: placement decisions with every candidate host's cost.
- [ ] 3.4 Weight cache with on-demand CAS fetch, bounds and LRU. Tests: `test_weight_cache.py`.
- [ ] 3.5 Generic process node generated from a catalog row; remove hand-written unit files once every unit is in the catalog. Tests: `test_process_node_catalog.py`.
- [ ] 3.6 Live qualification: FLUX depth declared once, placed by the fleet broker on a host with two free cards, weights fetched, a depth painting served.
