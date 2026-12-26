## Context

The same process owns the plan lock, snapshots and decision ledger. A host and an observing fleet broker have separate roots. A full scan of up to 20,000 snapshots while holding the plan lock caused delays longer than the chip embedding deadline. The deployment must preserve all prior replay hashes.

## Goals / Non-Goals

The broker must record the exact inputs it used, even with slow metadata reads. Keep the existing placement and request semantics. The standalone composition writer must finish retention before the short-lived process exits.

## Decisions

1. The caller writes one content-addressed gzip file by atomic replacement or touches the existing file. The hash crosses the ledger boundary only after that operation succeeds. A failed cleanup is counted and reported independently. A failure writing the evidence keeps the existing named failure path.
2. The broker store coalesces maintenance in a single daemon worker. It has one dirty flag and no queue of payloads, plans or request IDs. Start a sweep at most once per minute and include writes arriving during an earlier scan in a subsequent sweep. Release all scheduler locks before directory work. Bound outstanding new files and blocks while cleanup is stalled. Report saturation explicitly.
3. Scan oldest first by file modification time and account allocated blocks as before. Revalidate a removal against the scanned file identity and timestamps under synchronization for that path. A re-touch or replacement wins against an old observation. Unrelated paths do not wait on a slow removal. Do not follow symlinks or count unrelated files as evidence.
4. The default limits remain 20,000 files and 512 MiB per store with age eviction only for a configured window. A restart reconstructs the cleanup view from disk. Shared durable state and the planner need no migration.

## Risks / Trade-offs

A crash can interrupt a scan. The next active writer schedules another pass. Concurrent updates can leave a temporarily over-limit directory until a subsequent sweep. All busy-period growth and work queues are bounded. Name errors in worker startup, enumeration and deletion. Retain a usable decision reference when maintenance alone fails.

## Migration Plan

Compare a deterministic blocked scan with the normal broker and validate replay, busy writers, count, age and byte behavior. Update the affected broker through its dependency-aware drain. Verify its dependents, active implementation and natural request timing. Roll back the code under the same guard if required. Never delete the ledger to recover.

## Open Questions

The observed time also includes snapshot write completion. Compare subsequent intervals and request outcomes before attributing an end-to-end improvement.
