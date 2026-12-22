# Tasks

- [x] 1.1 `host_release.device_fences` / `fence_failure`; `status` reports `fence`, `switch` refuses before any change
- [x] 1.2 `rollout.fence_refusal`; planner skips fenced or unknown hosts; a fenced declared canary makes the set wait
- [x] 1.3 Executor: select waits by name, drain re-checks, a switch refusal aborts without counting an attempt
- [x] 1.4 Worker `report_device_fences` (default off); authority validates `device_fences`; roster carries it
- [x] 1.5 Tests: planner table, executor (real authority), host helper against a real HTTP broker and systemd
- [x] 1.6 Doc: `node-py/docs/worker-claims-and-rollout.md`
- [ ] 2.1 Deploy: reconciler from a release that has this change (executor path)
- [ ] 2.2 Deploy: authority, then `report_device_fences: true` per worker (planner path)
