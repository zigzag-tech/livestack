# Rollout honors exclusive device fences

## Why

On 2026-12-23 zz-tower0 runs a 19-hour training job under
`python -m livestack_node.fenced_exclusive_run --device-id zz-tower0/047c916a --owner histo-reader`.
Harmony honors that fence for GPU placement: the host broker holds a durable exclusive device lease
(`device_leases.py`). The worker-rollout path did not look at it. The executor (`rollout_exec.py`) could
stage, drain and restart that host's worker units mid-training, and the observe planner (`rollout.plan`)
proposed them as canaries.

## What changes

- The host helper (`host_release.py`) reads the host broker's `GET /harmony/device-leases` on every `status`,
  and its `switch` refuses `host_fenced` or `host_fence_unknown` before it changes anything. This is the
  second lock, like `worker_busy`.
- The executor does not select a worker whose host is fenced or whose fence state is unknown. It waits with
  `host_fenced:<device>:<owner>` or `host_fence_unknown[:<reason>]`. It reads the fences again before
  `drain`. A fence met after selection aborts the roll, gives the worker back and is not counted as an attempt.
- Workers may report `device_fences` (config `report_device_fences`, off by default; an older authority
  refuses the key). The authority validates the field, and the roster carries it as `device_fences`.
  `rollout.plan` marks such a worker `skipped='host_fenced:<device>:<owner>'`, or `host_fence_unknown` when
  nothing was reported. A set whose declared canary is skipped this way waits with the same reason.

Unknown is never "no fence". The one case read as "no fence" is a refused connection on a host with no
`livestack-hostd` unit installed (`no_broker`), because without a broker no broker-owned lease can exist.

## Boundaries

There is no override flag. A fenced host is rolled after its fence ends. `rollback` does not read fences,
because it restores the release the worker ran before and refusing it would leave a failed release in
place. No host, service or configuration is changed by this change.
