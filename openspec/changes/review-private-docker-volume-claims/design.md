# Private Docker disk review

## Context

The supervisor bind-mounts the attempt's own Docker data into the private runtime when no layer cache is configured. Exit code 75 is a retryable infrastructure result. A disk breach takes precedence over it, even when the contents of the attempt directory disprove that attribution.

## Decisions

Record positive private storage evidence at launch using worker-owned state. Preserve it through the ordinary and recovery paths. Require the current backend and launch evidence to agree. Review only on a supported final volume sample, clean memory and process counters and a provably stopped unit, before any Docker data removal. Include the data root, inputs, diagnostics and output in the bounded footprint. A missing root, external cache, reused environment, unrecognized backend, incomplete walk or any unrelated limit cannot improve an outcome. Never walk or clean another attempt or change a cache. Leave the artifact and retry paths unchanged. Code 75 stays an infrastructure outcome even after attribution succeeds.

## Recovery

The running journal stores the original backend only when private storage is known at launch. On a disputed Docker exit, checkpoint the attempt ID, exit code, original volume reading, review outcome and retained size in the same bounded journal before removing any Docker data. If the worker stops during cleanup or artifact upload, recovery requires a positive review matching the same final receipt. Preserve an inconclusive review across restart. Before this checkpoint, the Docker data directory must still exist for review. A pre-upgrade journal without launch evidence cannot relax a limit.

## Alternatives and verification

Increasing the disk declaration or ignoring a limit for Docker jobs hides genuine overages. Trusting the worker's current settings during recovery loses the binding to launch. Use the existing journal with one bounded field and test cold recovery. Reproduce with a real isolated Docker worker, concurrent writes outside its workspace, a real private overage and negative controls. Deploy only through the signed update path after verification. Reverting the worker leaves earlier receipts intact.
