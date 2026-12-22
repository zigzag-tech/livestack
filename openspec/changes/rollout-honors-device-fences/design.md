# Design

## How the fence reaches the rollout

The fence is the host broker's durable lease (hostd `DeviceLeaseStore`, active states `draining`,
`exclusive` and `expired_draining`), plus a local warm-gate flock that names no device. Before this change
nothing carried it to the workload authority.

1. **Executor (authoritative).** The host helper runs on the worker's host, piped from the reconciler's own
   source over ssh. It reads `http://127.0.0.1:8799/harmony/device-leases`. That is the endpoint hostd
   provides for "is my card held", it is async and costs one SQLite read. No worker or authority deploy is
   needed for this path: only the reconciler's code.
2. **Planner (observe).** The planner is pure and fed by roster entries, so the fence travels in the
   worker report (`device_fences`, read with the same `host_release.device_fences`) through the authority to
   the roster. The report key is opt-in, because an authority that predates it refuses unknown report keys.

## States

`clear` (broker answered, no active lease), `fenced` (one or more active leases, each with
`device_id`, `owner` and `state`), `no_broker` (connection refused and no hostd unit file installed), and
`unknown` with a reason (timeout, installed but stopped hostd, unreadable answer). `rollout.fence_refusal`
maps these to a refusal string, or to None for `clear` and `no_broker`. An absent or malformed value is
`host_fence_unknown`.

## Attempts

A fence-caused abort refunds the attempt, so a long training run cannot push a worker to `attempt_cap`
(`needs_operator`).
