## 1. Guarded upgrade

- [x] 1.1 Reproduce the listener gap and exercise a real isolated requester with clients queued while the new program starts. Verify no routing ledger work for health probes.
- [x] 1.2 Preserve the listener only on a verified managed archive switch. Test the inherited descriptor, reject mismatches and verify ordinary stop and unguarded signals. Keep request identity and the existing ledger.
- [x] 1.3 Preserve reader, service and source checks, require matching process and socket evidence and retain one recovery pair on error. Test busy, corrupt, legacy and repeated activations and verify no second start on failure.

## 2. Validate

- [x] 2.1 Validate the change and routing contract. Run the requester, routing and ledger suites on the deployment source and check bounded activation behavior.
