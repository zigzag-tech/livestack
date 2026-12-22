## Why

A requester router can continue waiting on upstream responses after the original HTTP clients leave. Five attempts to activate disconnect cancellation were blocked by connections even when the loopback listener had no readers. The archive installer also replaces its source before checking live activity, so a preflight on a separate SSH connection cannot cover the transfer.

## What Changes

- Add an opt-in guarded update to the existing requester router rollout. Support a single Linux user service, pinned archive and unchanged launcher, dependencies, and routing configuration.
- Stage once. Verify listener ownership and observe real local callers on the destination before switching. Distinguish orphaned upstream sockets on a pure proxy from clients still owed a reply.
- Preserve the active service and source when the guard refuses. Verify the new revision, contract and selected target after a successful activation.

## Impact

Requester-only rollout tooling. No serving nodes, production Hub configuration, broker administration, credentials or placement policy changes.
