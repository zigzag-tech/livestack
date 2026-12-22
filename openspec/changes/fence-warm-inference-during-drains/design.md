# Broker ownership

Hostd alone owns the atomically replaced drain ledger in the shared local ledger directory. An LLM facade takes a bounded read-only snapshot before ticket creation. The same directory and advertised `SELF_BASE/livestack` were verified on both affected hosts. An absent first ledger means the broker has issued no drain. A present but unreadable, malformed or oversized ledger blocks new tickets with a distinct diagnostic. Never instantiate a second writer. Limit reads to 1 MiB and reuse a validated snapshot only for the same file identity and revision. Test expiry against the clock on each call.

## Admission

An open node drain applies to the advertised node and every local queue on it. An open unit drain applies to that kind. A broker process restart only blocks admission to the broker. Honor acting and verifying until closed by the authority. A fencing or drained record past its deadline cannot continue fencing requests if a requester disappears.

The snapshot is the admission boundary. Requests already holding or waiting for a slot keep it. Both routed and direct resident requests use this boundary. No per-request RPC, extra load, retry or alternate recommendation is introduced. Rejection happens before creating a pending queue ticket. Return HTTP 429 with drain ID, reason, retry interval and a refused demand row keyed by request and drain ID. Keep the broker as the sole source of operator and owner metadata.

## Activation

Verify using temporary ledgers, actual ASGI requests and a contended real unit queue. Stage through the normal service release and guarded idle restart. Existing processes need one safe idle window before they can enforce the additional guard.
