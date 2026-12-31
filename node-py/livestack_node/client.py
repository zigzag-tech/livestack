"""Consumer client — lease-then-call over the /livestack REST facade, with
graceful degradation.

    with lease("diarize", base_url="http://127.0.0.1:8766/livestack"):
        requests.post(f"{POLYASR}/v1/diarize", ...)   # warm + protected

If ``base_url`` is omitted or the endpoint is unreachable (a standalone server
with no /livestack), yields a no-op lease and the call still hits the raw server,
which self-manages residence. Uses only the stdlib so consumers need no deps.
"""
from __future__ import annotations

import functools
import json
import threading
import time
import urllib.error
import urllib.parse
import uuid
from contextlib import contextmanager
from typing import Iterator, Optional

from . import transport


class _NoopLease:
    lease_id = None


@contextmanager
def lease(
    kind: str,
    *,
    base_url: Optional[str] = None,
    owner_id: str = "consumer",
    ttl_seconds: int = 120,
    heartbeat_interval: float = 30.0,
) -> Iterator[object]:
    if base_url is None:
        yield _NoopLease()
        return
    base = base_url.rstrip("/")
    try:
        res = _post(f"{base}/lease", {"kind": kind, "owner_id": owner_id, "ttl_seconds": ttl_seconds})
    except (urllib.error.URLError, OSError):
        yield _NoopLease()
        return
    lease_id = res.get("lease_id")
    if not lease_id:
        yield _NoopLease()
        return
    stop = threading.Event()

    def _beat() -> None:
        while not stop.wait(heartbeat_interval):
            try:
                _post(f"{base}/lease/{lease_id}/heartbeat", {"ttl_seconds": ttl_seconds})
            except (urllib.error.URLError, OSError):
                return

    beater = threading.Thread(target=_beat, name="lease-heartbeat", daemon=True)
    beater.start()
    try:
        yield res
    finally:
        stop.set()
        beater.join(timeout=1.0)
        try:
            _post(f"{base}/lease/{lease_id}/release", {})
        except (urllib.error.URLError, OSError):
            pass


def _post(url: str, body: dict, *, token: Optional[str] = None) -> dict:
    data = json.dumps(body).encode("utf-8")
    target, path = transport.split_target(url)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    _status, _headers, raw = transport.dial(
        target, "POST", path,
        headers=headers, body=data, timeout=5)
    return json.loads(raw.decode("utf-8")) if raw else {}


class LeaseLost(RuntimeError):
    """An exclusive lease was not granted authoritatively or stopped renewing."""


def admit(kind: str = "", *, requires: Optional[dict] = None, owner_id: str = "node",
          token: Optional[str] = None, owner_asserted: bool = False,
          timeout: float = 240.0, brokers: Optional[list] = None,
          exclusive_device: bool = False, device_lease_id: Optional[str] = None,
          device_lease_ids: Optional[list] = None,
          min_free_bytes: Optional[int] = None, wait_timeout_s: Optional[float] = None,
          request_id: Optional[str] = None, device_id: Optional[str] = None,
          queue_wait_s: Optional[float] = None,
          cancel: Optional[transport.Cancel] = None) -> dict:
    """Ask YakGrid to MAKE ROOM for `kind`, and say where it granted it.

    `queue_wait_s`: how long the broker may hold the request, planning it again
    as the fleet changes, before a refusal is final (the host broker's `wait_s`).

    `cancel`: cut the admission socket when the caller leaves a broker queue.
    It does not reverse a placement the broker has already committed.

    This is the missing half of arbitration. A node that loads a unit straight
    off an incoming request never asks the planner anything, so the planner
    never evicts anybody, and the load runs into whatever memory happens to be
    free. Observed exactly that way on node-a, 2026-09-06:

        ValueError: Free memory on device cuda:0 (6.9/23.56 GiB) on startup is
        less than desired GPU memory utilization (0.62, 14.61 GiB)

    5 GB of ASR and 5 GB of TTS were sitting idle on that card and would have
    been evicted the moment anyone asked. Nobody asked. YakGrid can only
    arbitrate what goes through it, and a direct call to a node went around it.

    `/admit` plans AND dispatches: victims are evicted on their own nodes before
    this returns, so the caller may load as soon as it sees its own device in
    `device_id`.

    Degradation is deliberate and NARROW: only when no broker ANSWERS does this
    return `granted: True, device_id: None, degraded: <why>`, meaning "proceed
    as if arbitration did not exist". An arbitration outage must not take a
    model offline. Exclusive and owner-lease admissions cannot degrade: their
    callers require an authoritative lease and get `LeaseLost` instead.

    A broker that answers and does not grant is a REFUSAL — `granted: False`
    with a `reason` — and a caller that loads anyway defeats the point. That
    distinction was missing on 2026-09-07: a node registered seconds earlier was
    not yet in the planner's world, the broker turned its own KeyError into
    `granted: True`, and the node ran vLLM into a card that still held a 22 GB
    model. Refusal and outage must not look alike.

    `token` is the caller's fleet credential: sent as `Authorization: Bearer`,
    it is how the broker knows WHO is asking instead of trusting the body's
    `owner`. Absent means "the broker decides from its own configuration" —
    against a broker with no principals configured (the whole fleet until the
    token rollout) that is exactly today's behaviour. `owner_asserted` marks
    that `owner_id` was vouched for by a fronting engine (its inbound
    `X-YakGrid-Owner` header), not chosen by the engine itself; the admission's
    ledger record carries the fact so a retrospective can tell "attune spent
    capacity" from "yakgrid-llm spent capacity without being told who was
    asking".
    """
    res, _base = _admit(
        kind, requires=requires, owner_id=owner_id, token=token,
        owner_asserted=owner_asserted, timeout=timeout, brokers=brokers,
        exclusive_device=exclusive_device, device_lease_id=device_lease_id,
        device_lease_ids=device_lease_ids,
        min_free_bytes=min_free_bytes, wait_timeout_s=wait_timeout_s,
        request_id=request_id, device_id=device_id, queue_wait_s=queue_wait_s,
        cancel=cancel)
    return res


def _admit(kind: str = "", *, requires: Optional[dict] = None, owner_id: str = "node",
           token: Optional[str] = None, owner_asserted: bool = False,
           timeout: float = 240.0, brokers: Optional[list] = None,
           exclusive_device: bool = False, device_lease_id: Optional[str] = None,
           device_lease_ids: Optional[list] = None,
           min_free_bytes: Optional[int] = None, wait_timeout_s: Optional[float] = None,
           request_id: Optional[str] = None, device_id: Optional[str] = None,
           queue_wait_s: Optional[float] = None,
           cancel: Optional[transport.Cancel] = None, on_hold=None) -> tuple:
    """One admission; `(answer, broker)`.

    A caller that can wait for a whole card outlives the broker's restart: told that new work is
    held back, or cut off by the restart, it asks again under the same id until `queue_wait_s` is
    over, and the broker keeps its place in line. `on_hold(answer)` hears each such answer."""
    ask = functools.partial(
        _admit_once, kind, requires=requires, owner_id=owner_id, token=token, owner_asserted=owner_asserted, brokers=brokers,
        exclusive_device=exclusive_device, device_lease_id=device_lease_id, device_lease_ids=device_lease_ids,
        min_free_bytes=min_free_bytes, wait_timeout_s=wait_timeout_s, device_id=device_id, cancel=cancel)
    if not (exclusive_device and queue_wait_s):
        return ask(timeout=timeout, request_id=request_id, queue_wait_s=queue_wait_s)
    request_id = request_id or f"exclusive-{uuid.uuid4().hex}"
    began = heard = time.monotonic()
    away = False        # the broker said it would be, or cut a line we stood in
    while True:
        left = queue_wait_s - (time.monotonic() - began)
        try:
            res, base = ask(timeout=max(5.0, timeout - (time.monotonic() - began)), request_id=request_id,
                            queue_wait_s=max(1.0, left), asks_again=True)
        except LeaseLost as e:
            cut = isinstance(e.__cause__, ConnectionError)
            gone = away and not isinstance(e.__cause__, urllib.error.HTTPError)
            if e.__cause__ is None or not (cut or gone) or left <= 0 or (not cut and time.monotonic() - heard > AWAY_S):
                raise
            heard = time.monotonic() if cut else heard
            away, pause = True, 1.0
        else:
            if res.get("granted") is True or not res.get("retry_after_s") or left <= 0:
                return res, base
            away, heard, pause = True, time.monotonic(), float(res["retry_after_s"])
            if on_hold is not None:
                on_hold(res)
        end = time.monotonic() + min(pause, 30.0, max(0.0, left))
        while time.monotonic() < end:
            if cancel is not None and cancel.cancelled:
                raise transport.Cancelled("cancelled")
            time.sleep(min(0.2, max(0.0, end - time.monotonic())))


# How long a broker that restarts may stay silent before a caller gives it up.
AWAY_S = 180.0


def _admit_once(kind: str = "", *, requires: Optional[dict] = None, owner_id: str = "node",
                token: Optional[str] = None, owner_asserted: bool = False,
                timeout: float = 240.0, brokers: Optional[list] = None,
                exclusive_device: bool = False, device_lease_id: Optional[str] = None,
                device_lease_ids: Optional[list] = None,
                min_free_bytes: Optional[int] = None, wait_timeout_s: Optional[float] = None,
                request_id: Optional[str] = None, device_id: Optional[str] = None,
                queue_wait_s: Optional[float] = None,
                cancel: Optional[transport.Cancel] = None, asks_again: bool = False) -> tuple:
    from .announce import broker_urls
    if device_lease_ids is not None:
        if device_lease_id is not None:
            raise ValueError("device_lease_id and device_lease_ids are mutually exclusive")
        if not device_lease_ids or len(set(device_lease_ids)) != len(device_lease_ids):
            raise ValueError("device_lease_ids must be nonempty and unique")
        device_lease_id = device_lease_ids[0]
    if exclusive_device and device_lease_id is not None:
        raise ValueError("exclusive_device and device leases are mutually exclusive")
    if exclusive_device and not device_id:
        raise ValueError("exclusive_device requires device_id")

    body = {"kind": kind, "owner": owner_id}
    if requires:
        body["requires"] = dict(requires)
    if owner_asserted:
        body["owner_asserted"] = True
    if exclusive_device:
        body["exclusive_device"] = True
        body["selector"] = {"device_id": device_id}
    if device_lease_ids is not None:
        body["device_lease_ids"] = list(device_lease_ids)
    elif device_lease_id is not None:
        body["device_lease_id"] = device_lease_id
    if min_free_bytes is not None:
        body["min_free_bytes"] = min_free_bytes
    if wait_timeout_s is not None:
        body["wait_timeout_s"] = wait_timeout_s
    if queue_wait_s:
        body["wait_s"] = queue_wait_s
    if asks_again:
        body["asks_again"] = True
    if request_id is not None:
        body["id"] = request_id

    headers = {"Content-Type": "application/json"}
    if token:
        # A credential rides its own header, never the body: bodies are logged,
        # proxied and pasted into bug reports, and a token must survive none of
        # those. `Authorization` is also what every other fleet endpoint speaks.
        headers["Authorization"] = f"Bearer {token}"
    last = None
    for base in (brokers if brokers is not None else broker_urls()):
        try:
            data = json.dumps(body).encode("utf-8")
            _status, _headers, raw = transport.dial(
                base, "POST", "/admit", headers=headers, body=data,
                timeout=timeout, **({"cancel": cancel} if cancel is not None else {}))
            res = json.loads(raw.decode("utf-8")) if raw else {}
            if exclusive_device or device_lease_id is not None:
                degraded = res.get("degraded") is not None
                if device_lease_id is not None and degraded:
                    raise LeaseLost(f"owner lease admission degraded: {res['degraded']}")
                if exclusive_device and res.get("granted") is True:
                    if degraded or res.get("device_id") is None:
                        raise LeaseLost("exclusive admission returned no authoritative device")
                    if not res.get("lease_id"):
                        raise LeaseLost("exclusive admission returned no lease_id")
            return res, base
        except (LeaseLost, transport.Cancelled):
            raise
        except (urllib.error.URLError, OSError, ValueError) as e:
            last = e
            continue
    res = {"granted": True, "device_id": None,
           "degraded": f"no broker answered ({last})"}
    if exclusive_device or device_lease_id is not None:
        raise LeaseLost(res["degraded"]) from last
    return res, None


@contextmanager
def exclusive_lease(kind: str, *, device_id: str, min_free_bytes: int,
                    owner_id: str = "node", token: Optional[str] = None,
                    brokers: Optional[list] = None, ttl_seconds: int = 120,
                    wait_timeout_s: float = 240, heartbeat_interval: float = 30,
                    request_id: Optional[str] = None,
                    queue_wait_s: float = 0,
                    cancel: Optional[transport.Cancel] = None) -> Iterator[dict]:
    """Hold an authoritative whole-device lease, renewing it until context exit.

    ``queue_wait_s`` is how long to wait in the device's FIFO line behind
    another request's lease before being refused; ``wait_timeout_s`` then
    bounds a stuck drain once this request is at the head (a tenant that is
    only busy finishing its work is waited for within ``queue_wait_s``).
    ``cancel`` cuts the wait (raising ``transport.Cancelled``); the broker sees
    the hang-up and gives up this request's place. The release is never cut."""
    if heartbeat_interval <= 0:
        raise ValueError("heartbeat_interval must be positive")
    res, base = _admit(
        kind, owner_id=owner_id, token=token, brokers=brokers,
        timeout=queue_wait_s + wait_timeout_s + 30, exclusive_device=True, device_id=device_id,
        min_free_bytes=min_free_bytes, wait_timeout_s=wait_timeout_s,
        request_id=request_id, queue_wait_s=queue_wait_s, cancel=cancel)
    if res.get("granted") is not True:
        raise LeaseLost(f"exclusive admission refused: {res.get('reason') or res}")
    lease_id = res["lease_id"]
    stop = threading.Event()
    heartbeat_failure = []

    def _beat() -> None:
        path = f"/lease/{urllib.parse.quote(str(lease_id), safe='')}/heartbeat"
        accepted_at = time.monotonic()
        while not stop.wait(heartbeat_interval):
            try:
                beat = _post(f"{base}{path}", {"ttl_seconds": ttl_seconds}, token=token)
            except (urllib.error.URLError, OSError, ValueError) as e:
                # A beat that does not arrive is not a lost lease: the broker
                # keeps it until ttl_seconds after the last accepted beat, so
                # keep trying until the next try could land after that.
                # Observed 2026-11-04 on node-a: one beat timed out in
                # a 6 s hostd stall, and a 30 min FLUX job that finished with
                # its 1800 s lease intact was answered 503 "heartbeat failed".
                if time.monotonic() + heartbeat_interval - accepted_at >= ttl_seconds:
                    heartbeat_failure.append(LeaseLost(f"heartbeat failed: {e}"))
                    return
                continue
            if beat.get("ok") is not True:
                heartbeat_failure.append(LeaseLost(f"heartbeat rejected: {beat}"))
                return
            accepted_at = time.monotonic()

    beater = threading.Thread(target=_beat, name="exclusive-lease-heartbeat", daemon=True)
    beater.start()
    body_failed = False
    try:
        yield res
    except BaseException:
        body_failed = True
        raise
    finally:
        stop.set()
        beater.join()
        release = None
        try:
            path = f"/lease/{urllib.parse.quote(str(lease_id), safe='')}/release"
            release = _post(f"{base}{path}", {}, token=token)
        except (urllib.error.URLError, OSError, ValueError):
            pass
        if not body_failed:
            if heartbeat_failure:
                raise heartbeat_failure[0]
            if release and release.get("ok") is False:
                detail = " ".join(str(release.get(key, ""))
                                  for key in ("reason", "error", "detail")).lower()
                if "expired" not in detail:
                    raise LeaseLost(f"exclusive lease release rejected: {release}")


class NoEligibleTarget(RuntimeError):
    """Nothing the fleet offered satisfied this caller's policy.

    Carries every rejection with its reason. A picker that returned `None`
    would make "the fleet has no TTS" and "every TTS is in the wrong region"
    the same event, and those want opposite responses: the first is an outage,
    the second is a correct refusal.
    """

    def __init__(self, kind: str, rejected: list):
        self.kind = kind
        self.rejected = rejected
        detail = "; ".join(f"{r['target_id']} ({r['why']})" for r in rejected[:6]) or "no candidates at all"
        super().__init__(f"no eligible {kind} target: {detail}")


def rank_snapshot(kind: str, *, brokers: Optional[list] = None,
                  vantage: Optional[str] = None, asker_region: Optional[str] = None,
                  timeout: float = 3.0) -> dict:
    """Ask a broker where a `kind` request should start. First broker that answers.

    The brokers are tried in order because the first is this node's own host
    broker by convention, and its view is the one whose distances were measured
    from here.
    """
    from .announce import broker_urls

    query = {"kind": kind}
    if vantage:
        query["via"] = vantage
    if asker_region:
        # Recorded by the broker, never applied by it — policy is the caller's.
        # Sending it is what makes the decision ledger readable afterwards.
        query["region"] = asker_region
    qs = urllib.parse.urlencode(query)

    last = None
    for base in (brokers if brokers is not None else broker_urls()):
        try:
            _status, _headers, raw = transport.dial(
                base, "GET", f"/fleet/rank?{qs}", timeout=timeout)
            return json.loads(raw.decode() or "{}")
        except (urllib.error.URLError, OSError, ValueError) as e:
            last = e
            continue
    raise NoEligibleTarget(kind, [{"target_id": "(broker)", "why": f"no broker answered ({last})"}])


def eligible_targets(ranking: dict, *, allow_regions=None,
                     allow_unknown_region: bool = False,
                     now: Optional[float] = None) -> tuple:
    """Apply the caller's policy to a ranking. Pure, so the policy is testable.

    Returns `(kept, rejected)`, both in the broker's own order, each rejected
    row carrying why it went.

    Two rules, and both are refusals rather than preferences:

    * **The TTL is enforced, not softened.** `fleet_rank` says a stale ranking
      is worse than none, because none falls back to a working default while
      stale looks authoritative. Past the TTL nothing is eligible.
    * **Unknown region is excluded by default.** A node that has not said where
      it is has not said it is here. The alternative — treating silence as a
      match — is how one unlabelled node in the wrong country quietly becomes
      the nearest thing the caller will accept.
    """
    now = time.time() if now is None else now
    generated_at = ranking.get("generated_at")
    ttl_s = ranking.get("ttl_s") or 0.0
    targets = list(ranking.get("targets") or [])
    targets.sort(key=lambda t: (t.get("rank") is None, t.get("rank") or 0))

    if generated_at is not None and ttl_s and now - float(generated_at) > float(ttl_s):
        age = now - float(generated_at)
        return [], [{"target_id": t.get("target_id", "?"),
                     "why": f"ranking is {age:.0f}s old, past its {ttl_s:.0f}s ttl"}
                    for t in targets] or [{"target_id": "(ranking)",
                                           "why": f"ranking is {age:.0f}s old, past its {ttl_s:.0f}s ttl"}]

    wanted = {r.strip().lower() for r in allow_regions} if allow_regions else None
    kept, rejected = [], []
    for t in targets:
        region = (t.get("region") or "").strip().lower() or None
        if wanted is not None:
            if region is None and not allow_unknown_region:
                rejected.append({"target_id": t.get("target_id", "?"),
                                 "why": "no region declared"})
                continue
            if region is not None and region not in wanted:
                rejected.append({"target_id": t.get("target_id", "?"),
                                 "why": f"region {region}, wanted {'/'.join(sorted(wanted))}"})
                continue
        kept.append(t)
    return kept, rejected


def parse_requirements(spec) -> dict:
    """`"voice:abc,engine:qwen"` -> `{"voice": "abc", "engine": "qwen"}`.

    A string because this arrives as one query parameter, and one parameter
    that a caller can read back in a log beats four the caller has to
    remember. Repeating a key keeps the last one — a request that says two
    voices wants neither ambiguity nor a silent AND.
    """
    if not spec:
        return {}
    if isinstance(spec, dict):
        return {str(k): str(v) for k, v in spec.items()}
    out = {}
    for clause in str(spec).split(","):
        clause = clause.strip()
        if not clause or ":" not in clause:
            continue
        key, _, value = clause.partition(":")
        key, value = key.strip(), value.strip()
        if key and value:
            out[key] = value
    return out


def satisfies(inventory, key: str, value: str) -> bool:
    """Does a node advertising `inventory` have `key` = `value`?

    An entry may be a scalar (`engine: qwen`) or a list (`voice: [id, id]`),
    and both mean "this node has it". Missing means NO — a node that cannot say
    it has the voice cannot be sent a request for that voice, and treating
    silence as a match is the same mistake as treating an unknown region as
    the local one.
    """
    if not isinstance(inventory, dict) or key not in inventory:
        return False
    have = inventory[key]
    if isinstance(have, (list, tuple, set)):
        return any(str(x) == value for x in have)
    return str(have) == value


def capable_targets(ranking: dict, requirements: dict) -> tuple:
    """Keep the targets that advertise every requirement; say why for the rest.

    Same shape and same order as `eligible_targets`, and separate from it
    because the two answer different questions: region is where the caller
    ALLOWS the work, capability is what the work NEEDS. A node can fail one
    and pass the other, and a reader of the rejection deserves to know which.
    """
    if not requirements:
        return list(ranking.get("targets") or []), []
    kept, rejected = [], []
    for t in ranking.get("targets") or []:
        inventory = t.get("inventory")
        missing = [f"{k}={v}" for k, v in requirements.items()
                   if not satisfies(inventory, k, v)]
        if missing:
            advertised = "nothing" if not isinstance(inventory, dict) or not inventory \
                else "/".join(sorted(inventory))
            rejected.append({"target_id": t.get("target_id", "?"),
                             "why": f"does not advertise {', '.join(missing)}"
                                    f" (advertises {advertised})"})
            continue
        kept.append(t)
    return kept, rejected


def choose(kind: str, *, allow_regions=None, allow_unknown_region: bool = False,
           brokers: Optional[list] = None, vantage: Optional[str] = None,
           asker_region: Optional[str] = None, timeout: float = 3.0,
           now: Optional[float] = None) -> dict:
    """The endpoint to send a `kind` request to, under this caller's policy.

    This is the half of placement the fleet broker deliberately does not do.
    It ranks by measured distance and records the asker's region without
    applying it, because "which regions may this account use" is policy and a
    broker that decided policy would be a second place for it to be wrong. So
    the caller states the policy, here, once — and every consumer gets the same
    enforcement instead of each writing its own host list.

    Raises `NoEligibleTarget` rather than falling back to something outside the
    policy. A caller that would rather have a distant engine than none says so
    by widening `allow_regions`.
    """
    ranking = rank_snapshot(kind, brokers=brokers, vantage=vantage,
                            asker_region=asker_region, timeout=timeout)
    kept, rejected = eligible_targets(ranking, allow_regions=allow_regions,
                                      allow_unknown_region=allow_unknown_region, now=now)
    if not kept:
        raise NoEligibleTarget(kind, rejected)
    best = kept[0]
    return {
        "endpoint": best.get("target_id"),
        "node": best.get("node"),
        "host_id": best.get("host_id"),
        "region": best.get("region"),
        "distance_ms": best.get("distance_ms"),
        "distance_band": best.get("distance_band"),
        # What the broker would have picked with no policy, so a caller can see
        # when policy changed the answer — and a ledger can record both.
        "broker_choice": ranking.get("chosen"),
        "reason": best.get("reason") or ranking.get("reason"),
        "rejected": rejected,
    }
