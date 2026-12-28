# Design: handler-capacity-shape-mix

## Durable state and boundaries

No new durable state is created. The authority (`WorkloadStore`, `workloads.sqlite` on the authority
host) remains the sole owner of jobs, attempts and worker reports. `capacity.admissible` runs inside
`WorkloadStore.handler_capacity`'s read transaction, builds `placement._ledger` once in memory, and
mutates only that in-memory ledger (`host_free`, `memory_terms`) during simulation; `ledger.busy` is
not mutated at all (`simulated_busy` is a separate set). Nothing is written to SQLite, the decision
ledger or anywhere else (this is a read-only capacity query, not a placement decision, so `place()`'s
decision-ledger obligation does not apply; placement itself is unchanged). Ids cross no process
boundary; ZZOPS reads the JSON response over the existing HTTP route.

## Shape set and bound

`_shapes(db, handler)` runs ONE bounded SQL query:

    SELECT id, spec FROM jobs WHERE json_extract(spec,'$.handler')=?
    ORDER BY created DESC LIMIT 64

It groups rows by `json.dumps` (sorted keys, compact separators) of
`{selector, need, admit}` (`selector` default `{}`, `need` default `{}`, `admit` default
`spec.get('admit') or spec.get('need') or {}`). Shapes are ordered by `(-count, canonical_key)`
and truncated to `MAX_SHAPES = 8`.

Fan-out bound: SQL queries = 1 for job templates (plus `admission_charge`'s constant-time
`_cpu_claim` / `_memory_claim` lookups, called once per shape, so <= 8 calls — independent of job
history length and seat count). Worker-loop work is bounded because each simulated job marks one
previously unbusy worker in `simulated_busy`, bounding non-empty cycles by `seats`, plus one final
zero-placement cycle. For 15 seats and 8 shapes that is < 2,000 in-memory worker checks.

## Replay algorithm

1. Build `ledger = placement._ledger(...)`, `draining` set, and `seats`: workers passing
   drain/handler-membership (`w['id'] not in draining and handler in report['handlers']`).
2. Precompute `running_workers` = set of worker ids in `seats` where `w['id'] in ledger.busy` and
   `running_handler.get(w['id']) == handler` (`running_handler` maps worker -> handler of its running
   attempt, computed from `ledger.active` where `state == 'running'`). Each counted worker adds 1 to
   its host's `entry['running']` once, so `running` never changes with simulated jobs.
3. Precompute `(admit, claim)` per shape via `placement.admission_charge(db, spec, ledger)` BEFORE any
   `placement.debit` mutates the ledger.
4. Cycle `r = 0, 1, ...`: iterate shape indices `[(i + r) % n_shapes for i in range(n_shapes)]`
   (rotated start). For shape index `si`, find the FIRST seat in `seats` (in `ledger.workers` order)
   that passes the non-resource gates for `shapes[si]` (not in `ledger.busy` or `simulated_busy`,
   not in `ledger.stale_capacity`, `execution_limit`, `compilation_policy`, `selector` match) and
   `placement.resource_refusal(w, report, admit_si, claim_si, ledger)` is None. On a match, call
   `placement.debit(host, admit_si, claim_si, ledger)`, add `w['id']` to `simulated_busy`, and
   increment `entry['admissible_now']` and `shape_admissible_now[si]` by 1. At most one placement per
   shape per cycle. Stop after the first full cycle that places 0 jobs (with 1 shape this is identical
   to the original single greedy pass).
5. `hosts[].refused`: after simulation, for every seat in `seats` NOT in `running_workers` and NOT in
   `simulated_busy`, evaluate shape 0's per-worker refusal (stale -> execution budget -> compilation ->
   selector -> busy (`worker_busy`) -> `resource_refusal`) and increment its host's `refused[code]`.
   For a single shape this equals the original `refused` dict exactly.
6. Return `dict(admissible=..., admissible_now=..., basis=..., charge=..., shapes=[...], hosts=...)`.
   When `len(shapes) == 1` keep `basis` text byte-identical to the current strings (both the "latest"
   string and the "no declared need" string). For `len(shapes) > 1`, `basis` names the number of shapes
   and window size. `charge` remains `dict(admit=<shape 0 admit>, memory_claim_bytes=<shape 0 claim>)`.

## Alternatives considered

- Per-selector query parameter and ZZOPS circuit per selector: more precise per shape, but requires a
  coordinated change and service redeploy of ZZOPS (`zz-tower2`) plus `conductor.ts` hot-path changes.
  Fixing the authority's `admissible` to reflect mixed-selector demand solves the live underutilization
  without touching ZZOPS, and remains compatible if per-selector queries are added later.
- Union of independent per-shape `admissible` runs: double-counts the same idle host CPU/RAM across
  shapes (overestimates concurrent capacity). Shared-ledger round-robin never double-counts because
  every simulated job debits the one shared ledger.
