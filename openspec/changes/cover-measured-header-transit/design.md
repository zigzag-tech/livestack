## Context

The router only starts its idle clock when it receives a response. The worker starts earlier, when it finishes writing. A request already sent by the router can then wait for delivery. A short client idle clock cannot bound the sum of the response delay, pool time and new header delay.

In 584 matched calls on the affected path the largest observed router-start to worker-receipt interval was 45.075 seconds. The largest observed worker-finish to router-finish interval was 2.573 seconds. Those are conservative proxies, include non-network processing and did not necessarily coincide. The route receipts do not identify a physical connection. Across the two failures the gaps from the previous completed router call were 0.654 and 0.755 seconds. In a disposable network namespace delaying only the next headers gave disconnects at 12.135 and 12.151 seconds after finishing the previous response. Delaying only the body succeeded.

## Decision

Allow 51 seconds in total for the two observed maxima and the existing three-second pool interval. Give the listener a sixty-second idle limit for scheduler variance. Keep the three-second router policy to avoid extending ordinary idle reuse. Closing every connection also worked in isolation but required two streams and adds a handshake and slow start for each request. A transport failure cannot establish whether a POST was accepted. Never resend on this evidence.

## Scope and bounds

The listener owns connections. The router and listener each own their existing bounded ledgers and correlate by the unmodified request ID. Idle expiration adds no admission or demand record. No additional data is persisted. The router still retains at most sixteen idle connections per pool. In-flight, admission, connection setup and shutdown limits are unchanged. A network stall beyond the available idle interval can still surface a transport failure.

## Rollout and rollback

Exercise the measured delay on real HTTP, a refusal at each end, expiry without demand and shutdown with idle sockets and active streams. Activate only on the affected listener through its idle guard. Verify the release identity and compare transport errors separately from capacity refusals and model results. Revert the listener change through the same guard if descriptor pressure or stop behavior regresses.
