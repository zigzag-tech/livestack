## 1. Verify body outcome

- [x] 1.1 Reproduce a successful receipt for a broken stream and a reader disconnect in real loopback traffic.
- [x] 1.2 Require normal response exhaustion for success, separate abandoned from transport and always release resources.
- [x] 1.3 Verify the demand record, slot count, speed and history, validate the routing specs and run integration checks.
- [ ] 1.4 Observe the guarded serving rollout and ordinary traffic before archiving.

On the original 5731cbcf service, two complete controls passed and both disconnects and a truncated upstream response were recorded as successful. After the change, all 19 focused lifetime, reader and history checks passed, including persisted speed reseeding. In isolation the full set of routing, queue and lifetime checks passed 548 tests and 13 subtests. All 22 specs and the delta validated.
