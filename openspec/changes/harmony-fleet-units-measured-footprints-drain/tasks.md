# Tasks

## 1. Measured footprints (first: everything else plans with them)

- [ ] 1.1 `footprints.py`: the store (append-only JSONL, bounded), key `(unit_id, shape)`, grow/decay rule. Tests: `test_footprints.py` (store bounds, decay, corrupt rows ignored). Ledger: a `footprint` record per new sample.
- [ ] 1.2 (VRAM per card done 2026-12-02: `ProcessNode.note_measured_hold`, nvidia-smi per-process for the worker's process tree, per-card peak reported as the split's shares, a total above the footprint raises it as `measured-load`; `test_measured_footprint.py`. Remaining: cgroup `memory.peak`, `VmPin`, load seconds, keyed by shape.) Process-node meter: per-card VRAM via NVML per-process, cgroup `memory.peak`, `VmPin`, load seconds; report in `/livestack/residence` as `measured`. Tests: `test_process_node_measure.py` with a scripted NVML and cgroup tree.
- [ ] 1.3 Broker: measured footprint replaces the declared one per shape; `GrantTooSmall.needs` recorded as a sample; migrate `needs-*.json`. Tests: `test_hostbroker_measured.py`, the 2026-12-02 FLUX case (38 GB declared, 43 GB measured). Ledger: candidate rows name the footprint source.
- [ ] 1.4 Reservation ledger discrepancy event when a resident unit's hold differs from its footprint. Tests in `test_reservation_ledger.py`.

## 2. Drain and restart

- [ ] 2.1 (scope `broker` built 2026-12-02 in hostd: `POST /harmony/drain`, `GET`/`DELETE /harmony/drain/{id}`, `GET /harmony/admissions`; new admissions fenced with `retry_after_s`, which the process node and harmony-llm honour; `safe_restart.py --broker` drains before restarting; `test_harmony_drain.py`. Not yet durable, no node/unit/card scopes, no owner notification.) `drains.py`: durable drain records and states; `POST /harmony/drain`, `GET /harmony/drain/{id}`. Tests: `test_drains.py` (state machine, restart recovery, deadline).
- [ ] 2.2 Fencing in admission (deferred with the drain's reason) and batch-aware draining. Tests: planner and hostd tests for fenced scopes. Ledger: defer records carry `drain_id`.
- [ ] 2.3 Actions: restart a node, switch a release drop-in with rollback, stop; verification probe. Tests with a fake systemd runner.
- [ ] 2.4 Owner notification (owner header, benchday mailbox hook) and broker self-drain with ledger handoff. Tests: `test_drains_notify.py`, `test_broker_handoff.py`.
- [ ] 2.5 `safe_restart.py` calls the drain endpoint; HARMONY.md replaces "restart only through safe_restart.py" with the drain operation.

## 3. Fleet-level unit placement

- [ ] 3.1 Catalog store and `POST/GET /harmony/units` on the fleet broker; import existing per-host unit files. Tests: `test_unit_catalog.py`. Ledger: a record per catalog change.
- [ ] 3.2 Host capacity advertisement (cards with ledger free/foreign, RAM, weight cache, engines). Tests: `test_host_advert.py`.
- [ ] 3.3 Fleet ranker for unit placement and the placement intent API on host brokers, with refusal and retry on the next host. Tests: `test_fleet_unit_placement.py` (cost terms, refusal path). Ledger: placement decisions with every candidate host's cost.
- [ ] 3.4 Weight cache with on-demand CAS fetch, bounds and LRU. Tests: `test_weight_cache.py`.
- [ ] 3.5 Generic process node generated from a catalog row; remove hand-written unit files once every unit is in the catalog. Tests: `test_process_node_catalog.py`.
- [ ] 3.6 Live qualification: FLUX depth declared once, placed by the fleet broker on a host with two free cards, weights fetched, a depth painting served.
