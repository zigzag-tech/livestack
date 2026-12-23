# Design

The clock for health is time since a successful residence read. An announce is never enough. An actual route with a fresh control-plane view still loses a model if observation of that model has stalled behind earlier network calls.

Keep a maximum of six residence reads in flight across an observe-only snapshot. Schedule only due, canonical peers. Use existing per-peer I/O deadlines. Pin work to the original registration, and consume completions on the thread that owns the snapshot. Record the actual I/O time. Emit successful membership evidence promptly, independently of earlier unfinished calls. Preserve ordered planning, alias priority, failure backoff, remembered placements, resource and degradation handling. Keep host reads sequential. No parallel mutation of global planning state and no change to freshness thresholds.

The resulting map is request-local and bounded by the broker roster. No extra network trips or persistent data. Preserve the existing number of calls even when a server refuses. Exercise one slow and several fast servers, duplicate paths, errors and a bound on concurrent work. Validate a controller rollout separately from the application release. Stop before any uncontrolled restart.

## Descriptor observations

The fleet response itself took 15.63 seconds in a live observation. Its generation timestamp was already 15.62 seconds old on arrival. Reading independent capability descriptors sequentially exposes every requester to the sum of missing peer deadlines. The installed broker also predates the per-node concurrent probe guard.

Give capability reads their own bounded six-slot window on the observe-only broker. Coalesce concurrent readers. Preserve the cache TTL and exclude unavailable and expired proof from eligibility. A reentrant request cannot wait for its own network operation. Name a pending or failed observation, preserve the membership row and never bless it as ready from a different registration. A successful response cannot report membership frozen before a slow batch.

A cohort of six missing servers can still consume every descriptor slot during an aligned expiry. Schedule descriptors with recent successful residence proof first, preserving roster order within each group. Always read the other eligible descriptors in the same round. This prioritizes positive evidence, without changing residence order, readiness conditions or routing weights.
