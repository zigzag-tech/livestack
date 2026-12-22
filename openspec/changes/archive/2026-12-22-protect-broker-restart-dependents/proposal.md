## Why

On December 22 a host broker reported a completed drain. Its service manager propagated the restart to speech recognition and synthesis. The recognition facade was busy. Its pending request needed the very broker that was fenced, and the service manager eventually killed the process. The host broker contract in _plans/fleet-broker.md describes fresh node state but omits service manager restart dependencies. A drained admission queue alone cannot prove those services idle.

## What Changes

- Before draining the broker, discover the local services that would also stop and verify their identity and current activity. Block the restart if a service is busy or unobservable.
- Repeat the checks after the drain and require the same dependency graph and process identities. Release the drain on refusal or failed activation.
- Verify the linked services recover with the broker and document the evidence and limits.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `harmony-drain-restart` extends the restart guard to services affected by broker lifecycle propagation.

## Impact

The broker branch of the existing guarded restart command and operator documentation. No daemon configuration, lease policy, model routing, client protocol or process supervisor changes.
