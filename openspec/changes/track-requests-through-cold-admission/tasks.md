## 1. Reproduce and repair

- [x] 1.1 Reproduce empty engine counters with real HTTP pending before dispatch. Verify both guard paths and the demand record for a later cold refusal.
- [x] 1.2 Count requests through response completion. Test success, exceptions, queued disconnects and an open stream without changing served demand or engine load.
- [x] 1.3 Verify legacy transport evidence, unreadable evidence, idle controls and fenced activation with real sockets and lifecycle records.

## 2. Verify

- [x] 2.1 Run the queue, real HTTP, drain, placement and admission tests. Check drain ID and demand status and validate the specifications.
- [ ] 2.2 Check activation on the fleet, verify the request counter and confirm the broker drain closes before archive.

The worker reproduced the uncounted HTTP admission and the attempted cold placement during a drain. After the fix 889 tests passed, including a real upload abort, a streaming disconnect, a normal stream, an open legacy socket, and a drained node returning 429 with its drain ID. Both supported WebSocket client versions observed the actual peer close code. These checks do not prove deployment.
