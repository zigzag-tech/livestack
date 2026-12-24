## Decisions

- **An absolute floor, 10 tok/s.** Healthy units here measure 40 to 130. A ratio to the best peer would need the fleet view on every request, including those that stay local.
- **The floor only opens the question; finish time decides it.** If the collapsed unit still finishes first, or is alone, it serves.
- **Measured only.** No figure means no opinion, as everywhere in `fleet_rank`. Requests that still reach the unit (short ones, overflow) refresh the figure, so a recovered unit returns by itself.
- **Only background work waits.** Someone may be waiting for anything else. The wait is at most half of the caller's allowance, 180 s, and half of what the slow answer would take.
- **The wait is charged to the caller's allowance**, in the forwarded body too, so no request queues longer than it asked.
- **The tower's CPU weight is configuration, not routing**: `CPUWeight=500` for harmony-llm (polyasr keeps 1000), in xc-setup.
