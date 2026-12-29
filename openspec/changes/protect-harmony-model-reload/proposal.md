## Why

At 09:48 UTC on December 25 a serving process passed its idle checks and restarted. Already admitted jobs had reserved part of the host memory that looked free to the OS. The host broker could only offer about 11 GiB while the load required 24 GiB. The worker took more than six minutes to serve again. Nine routed calls involving it ended in 503 during the interval. Startup health alone did not predict recovery.

## What Changes

- Check that a local LLM worker's resident units can regain their declared host memory before a direct restart.
- Use the local broker's read-only capacity record, including task reservations. Require recent evidence for the same service host and device.
- Check before opening a node fence and again immediately before dispatch. Keep existing handling of busy readers, queues and cancellation.

## Impact

The restart guard gains bounded, read-only checks. A refusal keeps the current worker. No workload eviction, claim change, request replay, new credential, placement action or extra serving call.
