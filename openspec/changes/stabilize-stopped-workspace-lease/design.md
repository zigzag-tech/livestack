# Stop local updates after execution

## Evidence

A complete release verification reported 227 passes and a single disk breach. The 64 MiB private Docker job exited zero, with clean process and memory counters and a 1,396,809,728 byte shared-volume increase. Review refused a changing directory. It passed when run alone. An isolated observer repeated the real bounded walk for 170 ms immediately after each of six real unit stops. Three of those windows included a rejected walk. All three had file notifications for atomic replacement of the lease in the root. No other writer appeared in those windows.

## Decisions

Serialize only local publication. Keep HTTP heartbeats, worker liveness observations, shutdown and result upload outside the lock. After the supervisor verifies the unit and cgroup are gone, publish the final zero under the lock and prevent any subsequent heartbeat from restoring a positive local deadline. Normal close still fences paths which never reached this point. A failed stop cannot take this path. Keep the existing cap on the walk and all directory-change checks. Avoid a retry after inconclusive measurement and avoid holding a lock through filesystem traversal.

## Validation

With the real authority fixture and supervisor, observe the local deadline before launch completes, then force the post-stop review to span at least two successful renewals. Check the zero deadline, stable root and successful handoff. Check both Docker backends, native work, fencing and recovery. Deliver only through signed self-update. The previous release remains usable on rollback.

## Verification

A real renewal during the handoff window reproduced the root timestamp failure before the change. After the change the active deadline was positive, the stopped deadline remained zero across two successful renewals, the root timestamp remained stable and the result was acknowledged. All 107 checks passed across lease, keep-alive, progress, disk attribution, supervision and targeted worker tests.

The same short diagnostic around six real stops found three inconclusive walks in 358 before the fix. It saw 361 complete walks and no change notifications after the fix. The walk count varies with execution speed, and the windows cover only these six controlled jobs. The observer ran only in an isolated test directory.
