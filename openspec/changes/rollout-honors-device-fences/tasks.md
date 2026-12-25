# Tasks

- [x] 1.1 `host_release.device_fences` / `fence_failure`; `status` reports `fence`, `switch` refuses before any change
- [x] 1.2 `rollout.fence_refusal`; planner skips fenced or unknown hosts; a fenced declared canary makes the set wait
- [x] 1.3 Executor: select waits by name, drain re-checks, a switch refusal aborts without counting an attempt
- [x] 1.4 Worker `report_device_fences` (default off); authority validates `device_fences`; roster carries it
- [x] 1.5 Tests: planner table, executor (real authority), host helper against a real HTTP broker and systemd
- [x] 1.6 Doc: `node-py/docs/worker-claims-and-rollout.md`
- [x] 2.1 Deploy: reconciler from a release that has this change (executor path). Done 2026-12-23: xc-tower-ubuntu `livestack-rollout-reconciler` moved from livestack-89165c16 to livestack-8c0e05d6 (verified identical to the build), restarted with no roll active; rollback = restore `~/.config/livestack-workloads/reconciler-release-current.conf.bak-fence-20261223`. zz-whitby held a histo-shapes exclusive lease at deploy time, so its groups wait until it ends.
- [ ] 2.2 Deploy: authority, then `report_device_fences: true` per worker (planner path)
