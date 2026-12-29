"""How many jobs of one handler the fleet could run at once NOW, judged by placement's own ledger.

`ready_workers` (store.handler_capacity) counts seats: ready, fresh, undrained workers serving the
handler. A seat is not a job. Several seats on one physical host share its memory, and a host whose
model server (a `host_services` tenant) holds most of its RAM at peak admits nothing however many
seats it offers. 2026-11-19: node-g offered 7 idle `benchday.e2e.full.v1` seats beside Strata's
~57 of 60 GB peak and took none of an 8-shard run, while ZZOPS sized its in-flight bound from the 7.

`admissible` replays admission over the same ledger `place` builds (placement._ledger): the same
charge (admission_charge), the same fit test (resource_refusal) and the same debit after each
admission, so a second seat on a host sees the first one's claim. Nothing is written.

Shapes: one handler's jobs do not all carry the same `selector` or `need` (branch gates ask for
`os: linux`; native-performance jobs add a label). Judging the whole handler by its single latest job
hid idle hosts whose labels did not match that one job (2026-12-28: `admissible` fell to 2 of 15 seats
while `zz-whitby` held 16 free CPU and 0% CPU stall). `_shapes` takes a bounded set of the handler's
recent job shapes (most frequent first) and the replay cycles through them round-robin, one simulated
job per shape per cycle against one shared ledger, so narrow-selector shapes never blind wider ones.
"""
import json

from . import placement

MAX_SHAPES = 8
SHAPE_WINDOW_JOBS = 64


def _shape_key(spec):
    need = spec.get("need") or {}
    admit = spec.get("admit") or need
    selector = spec.get("selector") or {}
    return json.dumps(dict(selector=selector, need=need, admit=admit),
                      sort_keys=True, separators=(",", ":"))


def _shapes(db, handler):
    """Bounded [(key, weight, spec)] most frequent first; at most MAX_SHAPES shapes from <= SHAPE_WINDOW_JOBS jobs."""
    rows = db.execute(
        "SELECT id, spec FROM jobs WHERE json_extract(spec,'$.handler')=? "
        "ORDER BY created DESC LIMIT ?", (handler, SHAPE_WINDOW_JOBS)).fetchall()
    grouped = {}
    for row in rows:
        spec = json.loads(row["spec"])
        key = _shape_key(spec)
        entry = grouped.get(key)
        if entry is None:
            grouped[key] = [1, spec, row["id"]]
        else:
            entry[0] += 1
    ordered = sorted(grouped.items(), key=lambda kv: (-kv[1][0], kv[0]))[:MAX_SHAPES]
    return [(key, val[0], val[1], val[2]) for key, val in ordered]


def _static_refusal(w, report, spec, compilation_policy, now, ledger):
    """Per-worker refusal independent of running/simulated occupancy and resource claims, or None."""
    if w["id"] in ledger.stale_capacity:
        return "host_capacity_stale"
    need = spec.get("need") or {}
    if any(value > report.get("execution_limit", {}).get(key, float("inf"))
           for key, value in need.items()):
        return "execution_budget_exceeded"
    if placement._compilation_refusal(compilation_policy, w, spec, now):
        return "compilation_refused"
    selector = spec.get("selector") or {}
    if any(report["labels"].get(k) != v for k, v in selector.items()):
        return "capability_absent"
    return None


def admissible(db, now, limits, principals, compilation_policy, handler, draining=()):
    """{admissible, admissible_now, basis, charge, shapes, hosts}.

    `admissible` = this handler's running attempts on counted seats plus `admissible_now` (jobs the
    shape mix can start now), summed over hosts and never above `ready_workers` (seats)."""
    ledger = placement._ledger(db, now, limits, principals)
    draining = set(draining) | ledger.draining
    shaped = _shapes(db, handler)
    if not shaped:
        # Placement charges a job only what it declares (no default vector exists), so with nothing
        # declared the only bound left is one attempt per worker.
        shaped = [("{}-default", 0, dict(handler=handler, need={}, selector={}), None)]

    charges = []
    for _key, _weight, spec, _job_id in shaped:
        _stored, admit, claim = placement.admission_charge(db, spec, ledger)
        charges.append((admit, claim))

    running_handler = {a["worker"]: json.loads(a["job_spec"])["handler"]
                       for a in ledger.active if a["state"] == "running"}
    hosts = {}
    seats = []
    running_workers = set()
    for w in ledger.workers:
        report = ledger.reports[w["id"]]
        if w["id"] in draining or handler not in report["handlers"]:
            continue  # not a seat: ready_workers does not count it either
        entry = hosts.setdefault(w["host"], dict(host=w["host"], seats=0, running=0, admissible_now=0, refused={}))
        entry["seats"] += 1
        seats.append(w)
        if w["id"] in ledger.busy and running_handler.get(w["id"]) == handler:
            entry["running"] += 1
            running_workers.add(w["id"])

    # Round-robin cycles over shapes against the one shared ledger, one job per shape per cycle,
    # rotating the starting shape each cycle so no shape wins host ties forever. A shape that fits
    # nowhere simply yields its turn; other shapes still place.
    simulated_busy = set()
    shape_now = [0] * len(shaped)
    n_shapes = len(shaped)
    round_index = 0
    while True:
        placed_this_round = 0
        for offset in range(n_shapes):
            si = (offset + round_index) % n_shapes
            spec = shaped[si][2]
            admit, claim = charges[si]
            for w in seats:
                wid = w["id"]
                if wid in ledger.busy or wid in simulated_busy:
                    continue
                report = ledger.reports[wid]
                if _static_refusal(w, report, spec, compilation_policy, now, ledger) is not None:
                    continue
                if placement.resource_refusal(w, report, admit, claim, ledger):
                    continue
                placement.debit(w["host"], admit, claim, ledger)
                simulated_busy.add(wid)
                hosts[w["host"]]["admissible_now"] += 1
                shape_now[si] += 1
                placed_this_round += 1
                break
        round_index += 1
        if placed_this_round == 0:
            break

    # Refusals on workers neither running this handler nor simulated above, for the primary shape
    # (identical to the original per-worker pass when there is only one shape).
    primary_spec = shaped[0][2]
    for w in seats:
        wid = w["id"]
        if wid in running_workers or wid in simulated_busy:
            continue
        report = ledger.reports[wid]
        code = _static_refusal(w, report, primary_spec, compilation_policy, now, ledger)
        if code is None:
            if wid in ledger.busy:
                code = "worker_busy"
            else:
                refusal = placement.resource_refusal(w, report, charges[0][0], charges[0][1], ledger)
                code = refusal["code"] if refusal else "worker_busy"
        entry = hosts[w["host"]]
        entry["refused"][code] = entry["refused"].get(code, 0) + 1

    out = []
    for entry in sorted(hosts.values(), key=lambda e: e["host"]):
        entry["admissible"] = entry["running"] + entry["admissible_now"]
        out.append(entry)
    total_now = sum(e["admissible_now"] for e in out)
    if len(shaped) == 1 and shaped[0][3] is not None:
        basis = (f"placement ledger replay of the latest {handler} job's charge (job {shaped[0][3][:8]}); "
                 "per host: running attempts of the handler plus jobs admissible now, one at a time")
    elif len(shaped) == 1:
        basis = (f"no {handler} job on record, so no declared need: placement charges an undeclared "
                 "dimension nothing, so each idle eligible seat counts as one job")
    else:
        basis = (f"placement ledger round-robin replay of {len(shaped)} job shapes from the latest "
                 f"{SHAPE_WINDOW_JOBS} {handler} jobs; per host: running attempts of the handler plus "
                 "jobs admissible now, one at a time; refused reports the primary (most frequent) shape")
    shapes_out = [dict(selector=s[2].get("selector") or {}, need=s[2].get("need") or {},
                       weight=s[1], admissible_now=shape_now[i])
                  for i, s in enumerate(shaped)]
    return dict(admissible=sum(e["admissible"] for e in out), admissible_now=total_now, basis=basis,
                charge=dict(admit=charges[0][0], memory_claim_bytes=charges[0][1]),
                shapes=shapes_out, hosts=out)
