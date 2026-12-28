## Why

A request arrived between the last reader check and the new requester becoming ready. The requester logged no route and the caller saw a transport error. The requester lifecycle in _plans/fleet-broker.md does not address arrivals after a green quiet check.

## What Changes

- A managed single-loopback Linux archive requester can retain its listening socket across a guarded change of program image.
- Verify the listener, revision, process and service before and after. Keep the existing staging, reader checks and bounded recovery. No second dispatch.

## Capabilities

### Modified Capabilities

- `harmony-llm-routing` protects arrivals during compatible requester upgrades.

## Impact

The first transition from a legacy requester still needs the normal guarded restart. No change to model servers, service definitions, public relays, multi-address routers, routing decisions or model admission.
