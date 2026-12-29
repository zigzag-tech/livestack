# Design

## Stop the stream, do not interrupt it

`allow_busy_preemption` would cut running calls. A longer wait would not help, because the stream has no gap. The missing step is to stop new work, let admitted work finish, and then evict an idle unit by the rules that already exist. That step is a unit drain, and serving nodes already honour it.

`Yield` is an action of the pure planner, so it is recorded in the decision ledger and can be replayed. It never evicts. A later plan does that when the unit is idle.

## Who is asked

- **Declared priority only.** Waiting lowers a request's effective priority number without regard to what it displaces. That is right for idle room. If it also counted here, an image job that waited ten minutes could fence off dictation.
- **Protection is unchanged.** The floor, the serve grace, the reload time and the batch window hold against yielding as they do against eviction.
- **The callers have somewhere to go.** Only a serving node knows both that it honours drains and what the fleet holds, so it reports one fact, `can_yield`. Another node on the same host does not count: the request may want its card too. No fleet view means no. A copy that is itself under a drain (`fenced` in the fleet view) does not count either, or two hosts making room would each rely on the other. Reports are up to about 20 s old, so two drains that start within that time can still overlap, as two idle evictions can today.
- **The room is usable.** A request whose own load outlasts its remaining wait asks nobody.

- **Whole-device claims are unchanged.** They are admitted by evictability, not priority, and have their own queue and lease rules.

## Who holds the drain

The waiting request. The drain closes when the request is granted, refused, times out or hangs up. Its deadline is a 30 s lease, renewed only while the planner still asks for the unit, so a dead broker cannot leave a unit fenced, and a restarted one closes it. One request may hold a unit for five minutes at most. A drain someone else opened is left alone.

## Where the callers go

A fenced unit with a warm copy elsewhere is not offered: the node ranks its unrouted requests over the fleet, and answers a warm-routed one `409 route_stale` before any byte, which every deployed router already follows to another target. With no warm copy the drain answers as before, 429 with `Retry-After`. This also applies to node drains for restarts.

## Risk

The remaining copy takes more load. This is a consequence of the priorities, and it happened before whenever an eviction found an idle instant. If image work should not displace a language model, change their priorities.
