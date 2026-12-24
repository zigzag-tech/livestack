"""Read-only fleet roster: the workers as the AUTHORITY sees them.

One answer to "who is on this fleet, are they alive, what are they doing, and why
is one not taking work" that merges what the operator CONFIGURED (the worker
principals the running authority holds) with what has REGISTERED (the workers
table) and what is RUNNING (attempts). Secrets never appear: only principal ids,
hosts and the claim_enabled flag leave this module.

Disagreements are the point. A configured worker that never registered, or went
silent; a registered worker nobody configured; a worker advertising a strict
subset of a same-host peer's handlers; a handler-release label that differs
between same-host peers; a worker whose last handler activation failed. Each is
named, not inferred from a missing row.
"""
import json

from . import claims, host_health, rollout
from .placement import _cpu_claim, charged_need

QUEUE_LIMIT = 50
HOLDERS_SHOWN = 6
BYPASS_ROWS = 5000
RESOURCES = (('cpu', 'cpu'), ('memory_bytes', 'memory'), ('disk_bytes', 'disk'))


def _age(now, seen):
    return max(0.0, round(now - seen, 1))


DESCRIBE_CHARS = 120
IDLE_WAIT_SECONDS = 60
# A worker offering under this share of its declared disk capacity is warned about before it offers 0.
DISK_SHRINKING_FRACTION = 0.5


def _about(spec):
    """What a job is about, from spec fields only (never tokens): `describe` and `origin`.

    `labels.describe` / `labels.origin` come first when a submitter set them (advisory text,
    not identity). Otherwise `describe` is synthesized from the payload: an e2e job reads
    "<purpose> <commit[:9]>: <first 2 selection ids> (+N)", a release job "release <component>
    build <n> plan <id[:8]>"."""
    labels = spec.get('labels') or {}
    payload = spec.get('payload') or {}
    describe = labels.get('describe') if isinstance(labels.get('describe'), str) else None
    if not describe:
        if payload.get('purpose') or payload.get('source_commit'):
            selection = payload.get('selection')
            if isinstance(selection, list) and selection:
                shown = ', '.join(str(item) for item in selection[:2])
                shown += f' (+{len(selection) - 2})' if len(selection) > 2 else ''
            else:
                shown = str(selection) if selection else ''
            describe = f"{payload.get('purpose') or payload.get('phase') or 'job'} " \
                       f"{str(payload.get('source_commit') or '')[:9]}: {shown}".strip(' :')
        elif payload.get('component'):
            describe = (f"release {payload['component']} build {payload.get('build_number')} "
                        f"plan {str(payload.get('plan_id') or '')[:8]}")
        else:
            describe = str(spec.get('handler') or '')
    origin = labels.get('origin') if isinstance(labels.get('origin'), str) else None
    return dict(describe=describe[:DESCRIBE_CHARS], origin=origin[:DESCRIBE_CHARS] if origin else None)


def _reasons(entry, fresh_seconds):
    """Why a worker would not take a new job now; empty means it would."""
    refusal = entry.get('policy_refusal')
    if refusal and not entry['connected']:
        return [f"refused_by_policy: {refusal['code']}"]
    if not entry['registered']:
        return ['never_registered']
    reasons = []
    if not entry['connected']:
        return [f"silent_{int(entry['last_seen_age_s'])}s_over_{int(fresh_seconds)}s_freshness"]
    if entry.get('host_health'):
        reasons.append(f"host_health_held by {entry['host_health']['owner']}: {entry['host_health']['reason']}")
    elif entry['claim_enabled'] is False:
        reasons.append('draining: claim_enabled=false')
    if not entry['ready']:
        reasons.append('worker_reports_not_ready')
    capacity, available = entry['capacity'] or {}, entry['available'] or {}
    for key, label in (('cpu', 'cpu'), ('memory_bytes', 'memory'), ('disk_bytes', 'disk')):
        if capacity.get(key, 0) > 0 and available.get(key, 0) <= 0:
            reasons.append(f'{label}_exhausted: available 0 of {capacity[key]:g}')
    host = entry['host_pressure'] or {}
    if host.get('memory_available_bytes') is not None and host.get('memory_reserve_bytes') is not None \
            and host['memory_available_bytes'] < host['memory_reserve_bytes']:
        reasons.append('memory_below_host_reserve')
    return reasons


def _host_pressure(report):
    host = report.get('host') or {}
    cpu = ((host.get('psi') or {}).get('cpu') or {})
    return {key: host.get(key) for key in ('memory_available_bytes', 'memory_reserve_bytes',
                                           'memory_total_bytes') if key in host} | (
        {'cpu_psi_full_avg60': cpu.get('full_avg60'), 'cpu_psi_some_avg60': cpu.get('some_avg60')}
        if cpu else {})


def _disagreements(entries):
    found = []
    for entry in entries:
        name = entry['id']
        refusal = entry.get('policy_refusal')
        if refusal and not entry['connected']:
            found.append(dict(worker=name, kind='refused_by_policy',
                              detail=f"its worker/report is refused {refusal['code']} (last refusal "
                                     f"{int(refusal['age_s'])}s ago); it is alive but cannot register"))
        elif entry['configured'] and not entry['registered']:
            found.append(dict(worker=name, kind='configured_never_registered',
                              detail='principal is configured on the authority but this worker has never reported'))
        elif entry['configured'] and not entry['connected']:
            found.append(dict(worker=name, kind='configured_silent',
                              detail=f"last report {entry['last_seen_age_s']}s ago (freshness window exceeded)"))
        if entry['registered'] and not entry['configured'] and not entry['remote']:
            found.append(dict(worker=name, kind='registered_not_configured',
                              detail='worker has a registration row but the authority holds no principal for it'))
        if entry['activation_failures']:
            failure = entry['activation_failures'][0]
            found.append(dict(worker=name, kind='handler_activation_failed',
                              detail=f"generation {failure.get('generation')}: {failure.get('reason')}"))
    live = [e for e in entries if e['connected']]
    by_host = {}
    for entry in live:
        by_host.setdefault(entry['host'], []).append(entry)
    for host, peers in sorted(by_host.items()):
        for entry in peers:
            mine = set(entry['handlers'])
            for peer in peers:
                theirs = set(peer['handlers'])
                if peer is not entry and mine < theirs:
                    found.append(dict(worker=entry['id'], kind='fewer_handlers_than_peer',
                                      detail=f"host {host}: lacks {sorted(theirs - mine)} that {peer['id']} serves"))
                    break
        # Release skew is only a disagreement between workers serving the SAME handler set
        # (same role); a compilation worker and a stager legitimately differ.
        roles = {}
        for entry in peers:
            roles.setdefault(tuple(sorted(entry['handlers'])), []).append(entry)
        for group in roles.values():
            keys = sorted({k for e in group for k in e['labels'] if k.endswith('handler_release')})
            for key in keys:
                values = {e['id']: e['labels'][key] for e in group if key in e['labels']}
                if len(values) > 1 and len(set(values.values())) > 1:
                    found.append(dict(worker=sorted(values)[0], kind='handler_release_skew',
                                      detail=f'host {host}: {key} differs across same-role peers: '
                                             + ', '.join(f'{w}={v[:12]}' for w, v in sorted(values.items()))))
    return found


def _gib(value):
    return f'{value / 2**30:.1f}GiB' if value >= 2**20 else f'{value:g}'


def _amount(key, value):
    return _gib(value) if key.endswith('_bytes') else f'{value:g}'


def _verdict(entry, spec, admit, host_held, worker_held=None, host_observed=None):
    """Why this worker has not taken the job: [] means nothing the roster can see blocks it.

    The resource arithmetic mirrors placement (a worker's observed free, less what every
    ACTIVE attempt on the same host has reserved) closely enough to NAME the holders; the
    authority's own last verdict stays alongside it as `reason`."""
    reasons = list(entry['ineligible_reasons'])
    if entry['running'] and not any(r.startswith('draining') for r in reasons):
        held = entry['running'][0]
        reasons.append(f"busy: holds attempt for job {held['job_id'][:8]} ({held['handler']})")
    for key, want in sorted((spec.get('selector') or {}).items()):
        if entry['labels'].get(key) != want:
            reasons.append(f"selector: label {key} is {entry['labels'].get(key)!r}, job requires {want!r}")
    capacity, available = entry['capacity'] or {}, entry['available'] or {}
    for key, label in RESOURCES:
        need = admit.get(key)
        if not need or key not in capacity:
            continue
        observed = min(capacity[key], available.get(key, capacity[key]))
        # Placement tests two bounds: this worker's ceiling less ITS OWN attempts, and the host (the
        # least-clamped worker's observation) less every attempt on it.
        own = (worker_held if worker_held is not None else host_held.get('total', {})).get(key, 0)
        host_total = host_held.get('total', {}).get(key, 0)
        host_obs = max(observed, (host_observed or {}).get(key, 0))
        if observed - own < need:
            reasons.append(f"{label}: needs {_amount(key, need)}, {_amount(key, max(0, observed - own))} free "
                           f"({_amount(key, observed)} observed less {_amount(key, own)} "
                           f"reserved by this worker's running attempts)")
        elif host_obs - host_total < need:
            reasons.append(f"{label}: needs {_amount(key, need)}, {_amount(key, max(0, host_obs - host_total))} free "
                           f"({_amount(key, host_obs)} observed less {_amount(key, host_total)} "
                           f"reserved by running attempts on host {entry['host']})")
    return reasons


def _authority_verdict(reason, worker):
    """The placement authority's own refusal for this worker on this job, else its job-level
    verdict when that is plain text, else None. Placement stores a list of per-worker rejections
    (host-ledger memory holds, disk, compilation...) that the roster's local arithmetic cannot see."""
    if isinstance(reason, list):
        for item in reason:
            if isinstance(item, dict) and item.get('worker') == worker and item.get('reason'):
                return str(item['reason'])
        return None
    return reason if isinstance(reason, str) and reason else None


def _queue(db, now, entries, cleanup_seconds, limit=QUEUE_LIMIT):
    """Queued jobs and, per worker serving the handler, the concrete reason it has not claimed.

    Placement already records its own last verdict on the job (`reason`); that is carried
    verbatim. Beside it: how long the job has waited, what the same hosts have started
    since it was submitted (a large job starved by smaller ones shows as `started_since`
    climbing while its reason stays a resource refusal), and who holds the capacity."""
    jobs = db.execute("SELECT id, owner, created, reason, spec FROM jobs WHERE state='queued' "
                      "ORDER BY COALESCE(json_extract(spec,'$.priority'),0) DESC, created, id LIMIT ?",
                      (limit,)).fetchall()
    if not jobs:
        return []
    # Same rule as placement: a `cleanup` attempt whose worker has been silent for cleanup_seconds
    # no longer holds capacity (the obligation stays, the reservation does not). Counting it here
    # reported a 15-day-dead worker's attempt as the blocker for jobs placement was free to place.
    active = db.execute("SELECT a.worker, a.host, a.job, a.need, j.spec FROM attempts a JOIN jobs j ON j.id=a.job "
                        "JOIN workers w ON w.id=a.worker WHERE a.state IN ('running','cleanup') "
                        "AND NOT (a.state='cleanup' AND w.seen<?)", (now - cleanup_seconds,)).fetchall()
    held, held_by_worker, cpu_learned = {}, {}, {}
    for row in active:
        host = held.setdefault(row['host'], dict(total={}, holders=[]))
        need = charged_need(db, json.loads(row['need']), json.loads(row['spec']), cpu_learned)
        mine = held_by_worker.setdefault(row['worker'], {})
        for key, value in need.items():
            host['total'][key] = host['total'].get(key, 0) + value
            mine[key] = mine.get(key, 0) + value
        host['holders'].append(dict(job_id=row['job'], worker=row['worker'],
                                    handler=json.loads(row['spec']).get('handler'), admit=need))
    started = db.execute("SELECT host, created FROM attempts WHERE created>=? ORDER BY created DESC LIMIT ?",
                         (min(job['created'] for job in jobs), BYPASS_ROWS)).fetchall()
    queue = []
    for job in jobs:
        spec = json.loads(job['spec'])
        admit = spec.get('admit') or spec.get('need') or {}
        cpu = _cpu_claim(db, spec, cpu_learned) if 'need' in spec else None
        if cpu is not None and 'cpu' in admit:
            admit = dict(admit, cpu=cpu)  # the measured claim placement charges
        serving = [e for e in entries if spec.get('handler') in e['handlers'] and e['registered']]
        hosts = {e['host'] for e in serving}
        reason = job['reason']
        try:
            reason = json.loads(reason) if reason else None
        except ValueError:
            pass
        workers = []
        for entry in serving:
            host_held = held.get(entry['host'], dict(total={}, holders=[]))
            host_observed = {}
            for peer in entries:
                if peer['host'] == entry['host']:
                    for key, value in (peer['capacity'] or {}).items():
                        host_observed[key] = max(host_observed.get(key, 0), min(
                            value, (peer['available'] or {}).get(key, value)))
            workers.append(dict(
                worker=entry['id'], host=entry['host'], state=entry['state'],
                blocked_by=_verdict(entry, spec, admit, host_held, held_by_worker.get(entry['id'], {}), host_observed),
                authority_verdict=_authority_verdict(reason, entry['id']),
                host_holders=sorted(host_held['holders'], key=lambda h: -sum(h['admit'].values()))[:HOLDERS_SHOWN]))
        queue.append(dict(
            job_id=job['id'], handler=spec.get('handler'), owner=job['owner'], **_about(spec),
            age_s=_age(now, job['created']), priority=spec.get('priority', 0), admit=admit,
            reason=reason, serving_workers=len(serving),
            started_since=sum(1 for row in started if row['host'] in hosts and row['created'] > job['created']),
            workers=workers))
    return queue


WALL_CLOCK_WARN_FRACTION = 0.8


def _warnings(entries, queue, queue_bound=None):
    """Workers that look available but are not doing what they could.

    `activation_failed_idle`: connected, idle, and its handler registry failed to activate — it can
    claim nothing and nothing else says so. `idle_while_claimable_work_waits`: idle and eligible,
    serves the handler of a job that has waited past IDLE_WAIT_SECONDS, and the roster can name no
    reason it has not claimed it. `silent_while_work_waits`: a configured worker that has stopped
    reporting while queued jobs it serves wait. `attempt_near_wall_clock_bound` / `queue_near_age_bound`: a
    running attempt or a queued job past 80% of the authority's wall-clock bound (it is fenced or expired at
    100%; the owner should split the work now). When the authority's own placement verdict names a refusal for
    that worker (e.g. a host-ledger hold) the warning is `idle_refused_by_authority` and carries it."""
    found = []
    by_id = {e['id']: e for e in entries}
    for entry in entries:
        if entry['connected'] and entry['state'] == 'idle' and entry['activation_failures']:
            found.append(dict(kind='activation_failed_idle', worker=entry['id'], host=entry['host'],
                              detail='; '.join(str(f)[:160] for f in entry['activation_failures'][:2])))
    for entry in entries:
        gone = entry.get('disk_unavailable')
        if entry['connected'] and gone:
            found.append(dict(kind='reserve_exceeds_free', worker=entry['id'], host=entry['host'],
                              detail=f"{gone['filesystem']}: free {_gib(gone['free_bytes'])} < reserve "
                                     f"{_gib(gone['reserve_bytes'])} ({gone['reason']}); offers 0 of "
                                     f"{_gib(gone['capacity_bytes'])}"))
        # Pre-exhaustion: the same reserve arithmetic that offers 0 later already offers less than
        # DISK_SHRINKING_FRACTION of the promised capacity now. Derived from the reported
        # capacity/available pair, so it needs no new report key.
        capacity_disk = (entry.get('capacity') or {}).get('disk_bytes') or 0
        offered_disk = (entry.get('available') or {}).get('disk_bytes')
        if (entry['connected'] and not gone and capacity_disk > 0 and offered_disk is not None
                and 0 < offered_disk < capacity_disk * DISK_SHRINKING_FRACTION):
            found.append(dict(kind='disk_offer_shrinking', worker=entry['id'], host=entry['host'],
                              detail=f"offers {_gib(offered_disk)} of {_gib(capacity_disk)}: free space on its "
                                     f"workspace or backing filesystem is nearing the reserve; reclaim before it reaches 0"))
        signal = entry.get('cpu_signal') or {}
        if entry['connected'] and signal.get('state') == 'inert':
            found.append(dict(kind='cpu_signal_inert', worker=entry['id'], host=entry['host'],
                              detail=f"{signal.get('policy')}: {signal.get('detail')}"))
    for entry in entries:
        for run in entry.get('running') or []:
            limit = run.get('wall_clock_limit_s')
            if limit and run['running_for_s'] > WALL_CLOCK_WARN_FRACTION * limit:
                found.append(dict(kind='attempt_near_wall_clock_bound', worker=entry['id'], host=entry['host'],
                                  job_id=run['job_id'], handler=run['handler'], running_for_s=run['running_for_s'],
                                  limit_s=limit, detail=f"{run.get('describe') or run['handler']}: running "
                                  f"{int(run['running_for_s'])}s of a {int(limit)}s wall-clock bound; it will be "
                                  "fenced and failed attempt_wall_clock_exceeded"))
    for job in queue:
        if queue_bound and job['age_s'] > WALL_CLOCK_WARN_FRACTION * queue_bound:
            found.append(dict(kind='queue_near_age_bound', job_id=job['job_id'], handler=job['handler'],
                              owner=job['owner'], waited_s=job['age_s'], limit_s=queue_bound,
                              detail=f"{job['describe']}: queued {int(job['age_s'])}s of a {int(queue_bound)}s bound; "
                                     "it will expire queue_age_exceeded"))
    silent = {}
    for job in queue:
        if job['age_s'] <= IDLE_WAIT_SECONDS:
            continue
        for part in job['workers']:
            entry = by_id.get(part['worker'])
            if entry and entry.get('configured') and entry.get('registered') and not entry['connected']:
                silent.setdefault(entry['id'], []).append(job)
            if entry and entry['eligible'] and entry['state'] == 'idle' and not part['blocked_by']:
                verdict = part.get('authority_verdict')
                found.append(dict(kind='idle_refused_by_authority' if verdict else 'idle_while_claimable_work_waits',
                                  worker=part['worker'], host=part['host'],
                                  job_id=job['job_id'], handler=job['handler'], waited_s=job['age_s'],
                                  detail=f"{job['describe']}: authority verdict: {verdict}" if verdict else job['describe']))
    for worker, jobs in sorted(silent.items()):
        entry = by_id[worker]
        refusal = entry.get('policy_refusal')
        found.append(dict(kind='refused_while_work_waits' if refusal else 'silent_while_work_waits', worker=worker,
                          host=entry['host'], waiting_jobs=len(jobs), waited_s=max(job['age_s'] for job in jobs),
                          detail=(f"its worker/report is refused {refusal['code']} while {len(jobs)} queued job(s) it "
                                  "serves wait" if refusal else
                                  f"no report for {int(entry['last_seen_age_s'] or 0)}s while {len(jobs)} queued job(s) "
                                  f"it serves wait; its unit may still read active on the host (see its worker.log)")))
    return found


def _policy_warnings(policy, entries):
    """Fleet-level: the compilation policy is about to expire, or already refuses every decision.

    Not tied to one worker (`worker` is None). `expiring` starts EXPIRY_WARN_SECONDS ahead so an
    operator renews it before the 403s start; once it is unusable the warning names the refused workers."""
    if not policy or policy['state'] == 'ok':
        return []
    refused = sorted(e['id'] for e in entries if e.get('policy_refusal') and not e['connected'])
    where = f"{policy['path']} revision {policy['revision']}"
    if policy['state'] == 'expiring':
        hours = policy['expires_in_s'] / 3600
        return [dict(kind='compilation_policy_expiring', worker=None, host=None, expires=policy['expires'],
                     expires_in_s=policy['expires_in_s'],
                     detail=f"{where} expires in {hours:.1f}h; at expiry every worker/report on a compilation host "
                            "is refused 403 compilation_policy_expired. Renew it (livestack HARMONY.md, "
                            "\"Compilation policy\")")]
    state = 'compilation_policy_expired' if policy['state'] == 'expired' else policy['state']
    since = (f" {-policy['expires_in_s'] / 3600:.1f}h ago" if policy['state'] == 'expired' else '')
    return [dict(kind='compilation_policy_unusable', worker=None, host=None, state=policy['state'],
                 refused_workers=refused,
                 detail=f"{where}: {state}{since}; every compilation decision and every worker/report on a "
                        f"compilation host is refused ({len(refused)} worker(s) refused: {', '.join(refused[:8]) or 'none yet'}"
                        f"{' ...' if len(refused) > 8 else ''}). Renew it (livestack HARMONY.md, \"Compilation policy\")")]


def build(store, principals):
    """The roster. `principals` is the authority's live set (server.principals)."""
    now = store.clock()
    fresh = store.limits.fresh_seconds
    with store.transaction() as db:
        rows = db.execute('SELECT id, host, boot, report, seen, ready FROM workers WHERE NOT EXISTS '
                          '(SELECT 1 FROM forgotten_workers f WHERE f.worker=workers.id AND f.seen>=workers.seen) '
                          'ORDER BY id LIMIT ?',
                          (store.limits.workers,)).fetchall()
        claim_rows = {r['worker']: r for r in db.execute('SELECT * FROM worker_claims')}
        withheld = claims.draining(db, now, {p.id: p for p in principals})
        held = host_health.held_hosts(db)
        running = db.execute(
            "SELECT a.worker, a.job, a.created, a.expires, j.spec FROM attempts a JOIN jobs j ON a.job=j.id "
            "WHERE a.state='running' ORDER BY a.created").fetchall()
    configured = {}
    for principal in principals:
        if principal.role == 'worker':
            configured.setdefault(principal.worker, principal)
    runs = {}
    for row in running:
        runs.setdefault(row['worker'], []).append(dict(
            job_id=row['job'], handler=json.loads(row['spec']).get('handler'), **_about(json.loads(row['spec'])),
            running_for_s=_age(now, row['created']), lease_remaining_s=max(0.0, round(row['expires'] - now, 1)),
            wall_clock_limit_s=store.attempt_wall_clock(json.loads(row['spec']))[0]))
    registered = {row['id']: row for row in rows}
    entries = []
    for worker in sorted(set(configured) | set(registered)):
        principal, row = configured.get(worker), registered.get(worker)
        report = json.loads(row['report']) if row else {}
        age = _age(now, row['seen']) if row else None
        connected = bool(row) and now - row['seen'] <= fresh
        inventory = report.get('handler_inventory') or {}
        entry = dict(
            id=worker, host=(principal.host if principal else row['host']),
            configured=principal is not None, registered=row is not None,
            remote=bool(row) and row['host'] in store.remote_hosts.values(),
            connected=connected, last_seen_age_s=age,
            claim_enabled=(worker not in withheld) if (principal or worker in claim_rows) else None,
            drain=claims.describe(claim_rows.get(worker), now),
            host_health=held.get(principal.host if principal else row['host']),
            host_boot_id=(report.get('host') or {}).get('boot_id'),
            ready=bool(row['ready']) if row else False,
            state='offline' if not connected else ('running' if runs.get(worker) else 'idle'),
            running=runs.get(worker, []),
            handlers=report.get('handlers', []),
            labels=report.get('labels', {}),
            capacity=report.get('capacity'), available=report.get('available'),
            host_pressure=_host_pressure(report),
            handler_generation=inventory.get('generation'),
            handler_releases=[dict(handler=r['handler_id'], release=r['release_digest'][:16])
                              for r in inventory.get('releases', [])],
            activation_failures=report.get('handler_activation_failures', []),
            platform_skips=report.get('handler_platform_skips', []),
            disk_unavailable=report.get('disk_unavailable'),
            reserve_exceeds_free=bool(report.get('disk_unavailable')),
            cpu_signal=report.get('cpu_signal'),
            unit=report.get('unit'),
            # The host's exclusive device fences as the worker last read them; None = not reported (unknown,
            # never "no fence"). rollout.plan skips a worker whose host is fenced or unknown.
            device_fences=report.get('device_fences'),
        )
        refusal = store.policy_refusals.get(worker)
        if refusal and (not row or refusal['at'] >= row['seen']):
            entry['policy_refusal'] = dict(code=refusal['code'], age_s=_age(now, refusal['at']))
            if not connected:
                entry['state'] = 'refused'
        reasons = _reasons(entry, fresh)
        entry['eligible'] = not reasons and connected
        entry['ineligible_reasons'] = reasons
        entries.append(entry)
    with store.transaction() as db:
        queue = _queue(db, now, entries, store.limits.cleanup_seconds)
        spec_row, _report, manifests = rollout.RolloutState(store).read(db)
    planned = rollout.plan(spec_row['body'] if spec_row else None, entries, manifests)['workers']
    for entry in entries:
        info = planned.get(entry['id'], {})
        entry['unit_state'] = info.get('unit_state', 'undeclared')
        entry['unit_desired'] = info.get('desired')
    policy = store.compilation_policy.status(now) if store.compilation_policy is not None else None
    return dict(now=round(now, 3), fresh_seconds=fresh, workers=entries, disagreements=_disagreements(entries),
                queue=queue, compilation_policy=policy,
                warnings=_policy_warnings(policy, entries) + _warnings(entries, queue, store.limits.max_queue_age_seconds),
                resource_audit=store.resource_audit())
