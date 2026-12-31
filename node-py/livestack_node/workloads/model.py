"""Wire validation and explicit storage limits for the workload service."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import math
import re


class WorkloadError(ValueError):
    """A client-visible refusal; never permission to run without admission."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class RefusedAfterCommit(WorkloadError):
    """A refusal raised inside a store transaction that is committed first: the transaction also
    carried work (such as closing an expired scope) that is true whether or not this request is."""


class ScopeClosed(RefusedAfterCommit):
    def __init__(self, key: str):
        super().__init__("scope_closed: scope %s is closed" % key, 409)
        self.scope = key


class ArtifactTooLarge(WorkloadError):
    """A result artifact is over this worker's upload bound. Retrying cannot
    shrink it, so it is terminal for the attempt (never a transient fault)."""

    def __init__(self, size: int, limit: int):
        super().__init__('upload byte limit exceeded: artifact is %d bytes, limit is %d bytes' % (size, limit), 413)
        self.size, self.limit = size, limit


@dataclass(frozen=True)
class Limits:
    active_jobs: int = 1000
    terminal_jobs: int = 10000
    workers: int = 128
    claims_per_worker: int = 32
    # Infrastructure outcomes retry once (two attempts in all). Measured
    # 2026-09-30: three attempts on a starved worker cost 41-99 minutes of wall
    # for nothing; a second look is worth it, a third rarely is.
    attempts: int = 2
    # Times a job survives its worker going dark without spending `attempts`: a machine going away says nothing
    # about the job. Any worker may go dark, so all are treated alike. Bounded, because a job that takes its
    # host down with it looks the same from here.
    worker_losses: int = 4
    record_bytes: int = 65536
    fresh_seconds: float = 60
    lease_seconds: float = 120
    # How long a cleanup hold may outlive the worker that owes its
    # acknowledgement. Generous against an ordinary worker restart, bounded
    # against a worker that never returns -- see `WorkloadStore._expire`.
    cleanup_seconds: float = 3600
    terminal_seconds: float | None = 14 * 86400
    # Source joins expire even for retained jobs; no new unbounded history.
    provenance_seconds: float = 86400
    # A job refused for the same coded reason by every candidate worker this long raises one event.
    stall_report_seconds: float = 300
    # A queued job older than this outranks priority and holds the resources it is short of (placement.py).
    starvation_seconds: float = 600
    # Persistent task environments are disk-only acceleration state. These
    # bounds are independent of the job/attempt limits above: a parked
    # environment never consumes a running-job slot.
    environment_registry: int = 1024
    environments_per_owner: int = 64
    environment_idle_seconds: float | None = 7 * 86400
    environment_generation_seconds: float | None = 30 * 86400
    environment_affinity_seconds: float = 15
    environment_sweep_rows: int = 64
    environment_sweep_seconds: float = 5
    # Handlers whose submissions MUST carry a non-empty `labels.describe` (a short human
    # statement of what the job is for) and a `labels.origin` of the form kind:name with kind in
    # agent|human|system (who submitted it). BOTH are advisory text for people reading the queue:
    # origin is NOT authentication or authorization -- the caller's principal is the only identity
    # the authority trusts. Empty = nothing required. Set from authority.json
    # `limits.describe_required_handlers`; switch on only after every submitter sends both.
    describe_required_handlers: tuple = ()
    # Work scopes (openspec work-scopes-and-cascade-cancel). A scope is an owner's handle on a set of
    # jobs; closing it cancels them. Every scope carries a lease: default 30 minutes, bounded 5..240
    # minutes (owner decision 2026-10-08), renewed by the submitter's heartbeat. Hard ceilings are
    # enforced in __post_init__ so configuration can only lower them.
    scope_lease_default_seconds: float = 1800
    scope_lease_min_seconds: float = 300
    scope_lease_max_seconds: float = 14400
    scope_jobs: int = 256
    scopes_per_owner: int = 256
    # Handlers that REFUSE an unscoped submission; same shape as describe_required_handlers.
    scope_required_handlers: tuple = ()
    # Declared placement priority per handler id: {handler: integer in [0, 1000000]}. A job's effective priority
    # is max(its own `priority`, its handler's entry), so a handler class (release builds) outranks another
    # (e2e) without every submitter sending the number. A waiting job holds the host resources it lacks
    # against strictly lower effective priority (placement._hold_for_priority). Set from authority.json
    # `limits.handler_priority`; the authority reads it at start only (like every limit, SIGHUP skips it).
    handler_priority: dict = field(default_factory=dict)
    # Authority-wide wall-clock bounds on SHARED capacity (rule 10: a named bound and its enforcer,
    # WorkloadStore._job_verdict). An attempt running longer than `max_attempt_seconds` is fenced and its job
    # fails `attempt_wall_clock_exceeded`; a job queued longer than `max_queue_age_seconds` expires
    # `queue_age_exceeded`. A submitter may only LOWER the attempt bound (`max_attempt_seconds`, schema 4).
    # The only way to run longer is an explicit, reasoned `wall_clock_exceptions` entry per handler:
    # {handler: {"max_attempt_seconds": N, "reason": "why this cannot be split"}}; empty by default.
    # Read at authority start only, like every limit.
    max_attempt_seconds: float = 10800
    max_queue_age_seconds: float = 86400
    wall_clock_exceptions: dict = field(default_factory=dict)

    HARD_ATTEMPT_CEILING = 86400

    def attempt_ceiling(self, handler):
        """(seconds, source) of the longest an attempt of `handler` may run: `exception` or `global`."""
        entry = self.wall_clock_exceptions.get(handler)
        if entry is not None:
            return entry["max_attempt_seconds"], "exception"
        return self.max_attempt_seconds, "global"

    def __post_init__(self):
        if (isinstance(self.provenance_seconds, bool) or
                not isinstance(self.provenance_seconds, (int, float)) or
                not math.isfinite(self.provenance_seconds) or
                not 60 <= self.provenance_seconds <= 7 * 86400):
            raise ValueError('provenance_seconds must be in [60, 604800]')
        for name_ in ("max_attempt_seconds", "max_queue_age_seconds"):
            value = getattr(self, name_)
            if (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
                    or not 30 <= value <= self.HARD_ATTEMPT_CEILING):
                raise ValueError(f"{name_} must be in [30, {self.HARD_ATTEMPT_CEILING}]; it cannot be disabled")
        exceptions = self.wall_clock_exceptions
        if not isinstance(exceptions, dict) or len(exceptions) > 16:
            raise ValueError("wall_clock_exceptions must map at most 16 handler ids to entries")
        for handler, entry in exceptions.items():
            seconds = entry.get("max_attempt_seconds") if isinstance(entry, dict) else None
            reason = entry.get("reason") if isinstance(entry, dict) else None
            if (not isinstance(handler, str) or not handler or not isinstance(entry, dict)
                    or set(entry) != {"max_attempt_seconds", "reason"}
                    or isinstance(seconds, bool) or not isinstance(seconds, (int, float))
                    or not self.max_attempt_seconds < seconds <= self.HARD_ATTEMPT_CEILING
                    or not isinstance(reason, str) or not 8 <= len(reason.strip()) <= 240):
                raise ValueError("a wall_clock_exceptions entry is {max_attempt_seconds above the global bound and "
                                 f"at most {self.HARD_ATTEMPT_CEILING}, reason: 8..240 characters}} (%r)" % (handler,))
        declared = self.handler_priority
        if (not isinstance(declared, dict) or len(declared) > 64
                or any(not isinstance(k, str) or not k or isinstance(v, bool) or not isinstance(v, int)
                       or not 0 <= v <= 1_000_000 for k, v in declared.items())):
            raise ValueError("handler_priority must map at most 64 handler ids to integers in [0, 1000000]")
        required = self.describe_required_handlers
        if (isinstance(required, (str, bytes)) or not isinstance(required, (list, tuple))
                or any(not isinstance(item, str) or not item for item in required)):
            raise ValueError("describe_required_handlers must be a list of handler ids")
        object.__setattr__(self, "describe_required_handlers", tuple(required))
        scoped = self.scope_required_handlers
        if (isinstance(scoped, (str, bytes)) or not isinstance(scoped, (list, tuple))
                or any(not isinstance(item, str) or not item for item in scoped)):
            raise ValueError("scope_required_handlers must be a list of handler ids")
        object.__setattr__(self, "scope_required_handlers", tuple(scoped))
        for name_ in ("scope_lease_default_seconds", "scope_lease_min_seconds", "scope_lease_max_seconds",
                      "scope_jobs", "scopes_per_owner"):
            value = getattr(self, name_)
            if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name_} must be positive and finite")
        if self.scope_jobs > 1024 or self.scopes_per_owner > 1024:
            raise ValueError("scope limits may only be lowered from their hard ceilings of 1024")
        if not self.scope_lease_min_seconds <= self.scope_lease_default_seconds <= self.scope_lease_max_seconds:
            raise ValueError("scope lease default must lie between its minimum and maximum")
        if self.scope_lease_max_seconds > 240 * 60 or self.scope_lease_min_seconds < 5 * 60:
            raise ValueError("scope lease bounds are 5..240 minutes; configuration may only narrow them")
        for name in ("active_jobs", "terminal_jobs", "workers", "claims_per_worker",
                     "attempts", "record_bytes", "fresh_seconds", "lease_seconds",
                     "cleanup_seconds", "starvation_seconds", "environment_registry", "environments_per_owner",
                     "environment_affinity_seconds", "environment_sweep_rows", "environment_sweep_seconds"):
            value = getattr(self, name)
            if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be positive and finite")
        if self.attempts > 3:
            raise ValueError("attempts cannot exceed three")
        if type(self.worker_losses) is not int or not 0 <= self.worker_losses <= 32:
            raise ValueError("worker_losses must be an integer in [0, 32]")
        if self.terminal_seconds is not None and (
                not math.isfinite(self.terminal_seconds) or self.terminal_seconds <= 0):
            raise ValueError("terminal_seconds must be positive or None (deletion disabled)")
        for field in ("environment_idle_seconds", "environment_generation_seconds"):
            value = getattr(self, field)
            # An unset or zero environment retention window disables destructive
            # expiry. New environment admission then fails closed in the store.
            if value is not None and (not math.isfinite(value) or value < 0):
                raise ValueError(f"{field} must be positive, zero, or None")
        if self.environment_registry > 1024 or self.environments_per_owner > 64 or self.environment_sweep_rows > 64:
            raise ValueError("environment limits may only be lowered from their hard ceilings")
        if self.environment_affinity_seconds > 15:
            raise ValueError("environment affinity may not exceed its 15 second hard ceiling")


ORIGIN_PATTERN = re.compile(r"^(agent|human|system):.{1,100}$")
AVOID_LABEL_WORKER = "yakgrid.avoid.worker"
AVOID_LABEL_SIGNATURE = "yakgrid.avoid.signature"
# (worker, signature) label pairs placement reads, current names first; submitters are renamed separately.
AVOID_LABELS = ((AVOID_LABEL_WORKER, AVOID_LABEL_SIGNATURE), ("harmony.avoid.worker", "harmony.avoid.signature"))


def failure_signature(record) -> str | None:
    """A stable, short name for WHY an infrastructure attempt ended, or None.

    `<tag>-<hash8>`: the tag is the worker's own error name (or `exit<code>`),
    the hash covers the error, detail and exit code with digits collapsed and
    only the first line kept, so a timestamp or pid in a message does not make
    two identical failures look different. Bounded: at most 41 characters.
    """
    if not isinstance(record, dict) or record.get("outcome") != "infrastructure":
        return None
    result = record.get("result")
    result = result if isinstance(result, dict) else {}
    error, detail, code = result.get("error"), result.get("detail"), result.get("exit_code")
    tag = str(error) if error else (f"exit{code}" if code is not None else "unknown")
    tag = re.sub(r"[^A-Za-z0-9_.]", "_", tag)[:32]
    first_line = (str(detail or "").strip().splitlines() or [""])[0]
    normal = re.sub(r"\d+", "#", f"{error}|{first_line}|{code}".lower())[:200]
    return f"{tag}-{hashlib.sha256(normal.encode()).hexdigest()[:8]}"


def encode(value, limit: int = 65536) -> str:
    try:
        text = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise WorkloadError("invalid JSON value") from exc
    if len(text.encode()) > limit:
        raise WorkloadError("record byte limit exceeded", 413)
    return text


def name(value, field: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_./:@-]{1,160}", value):
        raise WorkloadError(f"invalid {field}")
    return value


def resources(value) -> dict:
    if not isinstance(value, dict) or not value or len(value) > 32:
        raise WorkloadError("resources must be a nonempty vector of at most 32 dimensions")
    result = {}
    for key, number in value.items():
        name(key, "resource dimension")
        if (isinstance(number, bool) or not isinstance(number, (float, int))
                or not math.isfinite(number) or number < 0 or number > 1e18):
            raise WorkloadError(f"invalid resource quantity: {key}")
        result[key] = float(number)
    return result


def _number(value, field, *, nullable=False):
    if value is None and nullable:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
            or value < 0 or value > 1e18:
        raise WorkloadError(f"invalid host report field: {field}")
    return value


def host_view(value) -> dict:
    """A worker's measured host block (livestack_node.hostview). Closed and bounded.

    Readings the worker could not take are null and stay null: unknown is never zero.
    """
    keys = {"memory_total_bytes", "memory_available_bytes", "memory_reserve_bytes",
            "swap_in_bytes_per_second", "psi", "attempts", "services"}
    # `boot_id` (optional): the kernel boot the readings were taken in. Placement treats a report
    # from an older boot than the host's newest as stale capacity (a reboot invalidates it).
    if not isinstance(value, dict) or not keys <= set(value) <= keys | {"boot_id"}:
        raise WorkloadError("invalid host report")
    boot_id = value.get("boot_id")
    if boot_id is not None and (not isinstance(boot_id, str) or not re.fullmatch(r"[0-9a-f-]{8,64}", boot_id)):
        raise WorkloadError("invalid host report boot_id")
    out = {k: _number(value[k], k) for k in ("memory_total_bytes", "memory_available_bytes",
                                              "memory_reserve_bytes")}
    if boot_id is not None:
        out["boot_id"] = boot_id
    out["swap_in_bytes_per_second"] = _number(value["swap_in_bytes_per_second"], "swap_in", nullable=True)
    psi = value["psi"]
    windows = {"some_avg10", "some_avg60", "full_avg10", "full_avg60"}
    if not isinstance(psi, dict) or set(psi) != {"memory", "io", "cpu"}:
        raise WorkloadError("invalid host report psi")
    out["psi"] = {}
    for resource, reading in psi.items():
        if reading is not None and (not isinstance(reading, dict) or set(reading) != windows):
            raise WorkloadError("invalid host report psi")
        out["psi"][resource] = None if reading is None else {
            w: _number(reading[w], "psi", nullable=True) for w in sorted(windows)}
    attempts, services = value["attempts"], value["services"]
    if not isinstance(attempts, dict) or len(attempts) > 64 or not isinstance(services, dict) or len(services) > 32:
        raise WorkloadError("invalid host report tenants")
    out["attempts"] = {}
    for attempt, current in attempts.items():
        if not isinstance(attempt, str) or not re.fullmatch(r"[0-9a-f]{32}", attempt):
            raise WorkloadError("invalid host report attempt id")
        out["attempts"][attempt] = _number(current, "attempt memory")
    out["services"] = {}
    for service, reading in services.items():
        # `resident` (optional): True = every unit loaded, so no load spike can
        # recur; False or null (unreadable) = a spike may come and is charged.
        if (not isinstance(service, str) or not 0 < len(service) <= 256 or not isinstance(reading, dict)
                or not {"current_bytes", "peak_bytes"} <= set(reading) <= {"current_bytes", "peak_bytes", "resident"}
                or reading.get("resident") not in (True, False, None)):
            raise WorkloadError("invalid host report service")
        out["services"][service] = {k: _number(reading[k], "service memory") for k in ("current_bytes", "peak_bytes")}
        if "resident" in reading:
            out["services"][service]["resident"] = reading["resident"]
    return out


def labels(value) -> dict:
    if not isinstance(value, dict) or len(value) > 64:
        raise WorkloadError("invalid labels")
    for key, val in value.items():
        name(key, "label")
        if not isinstance(val, str) or len(val) > 256:
            raise WorkloadError("invalid label value")
    return dict(value)


PROGRESS_MESSAGE_BYTES = 200
PROGRESS_TOTAL_MAX = 10**7


def _single_line(text: str, limit: int) -> str:
    """Control characters (newlines included) become spaces; cut at `limit` bytes on a character boundary."""
    text = "".join(" " if ord(c) < 32 or ord(c) == 127 else c for c in text)
    return text.encode()[:limit].decode(errors="ignore")


def progress(value) -> dict:
    """Progress contract v1 (openspec attempt-progress-reporting):
    {phase, done?, total?, unit?, fraction?, message?, beat?}, with the jingway `detail` kept as an alias
    of `message`. Unknown keys are refused. `message` is one line of at most 200 bytes and is
    refused above that; the legacy `detail` (up to 1024 characters) is sanitised and cut to 200
    bytes instead, so older handlers keep working. Times are never accepted: the authority stamps them."""
    allowed = {"phase", "detail", "fraction", "done", "total", "unit", "message", "beat"}
    if not isinstance(value, dict) or set(value) - allowed:
        raise WorkloadError("progress must carry phase and optional done/total/unit/fraction/message")
    phase = value.get("phase")
    if not isinstance(phase, str) or len(phase) > 64:
        raise WorkloadError("invalid progress phase")
    name(phase, "progress phase")
    result = {"phase": phase}
    detail = value.get("detail")
    if detail is not None:
        if not isinstance(detail, str) or len(detail) > 1024:
            raise WorkloadError("invalid progress detail")
        result["detail"] = _single_line(detail, PROGRESS_MESSAGE_BYTES)
    message = value.get("message")
    if message is not None:
        if (not isinstance(message, str) or len(message.encode()) > PROGRESS_MESSAGE_BYTES
                or any(ord(c) < 32 or ord(c) == 127 for c in message)):
            raise WorkloadError("progress message must be one line of at most 200 bytes")
        result["message"] = message
    for key in ("done", "total"):
        count = value.get(key)
        if count is not None:
            if isinstance(count, bool) or not isinstance(count, int) or not 0 <= count <= PROGRESS_TOTAL_MAX:
                raise WorkloadError(f"progress {key} must be an integer in [0, {PROGRESS_TOTAL_MAX}]")
            result[key] = count
    beat = value.get("beat")
    if beat is not None:
        # A liveness counter the supervised wrapper bumps on every tick (process output, byte
        # progress), so a long single step still changes the document and moves `changed_at`.
        if isinstance(beat, bool) or not isinstance(beat, int) or not 0 <= beat <= 2**31:
            raise WorkloadError("progress beat must be a non-negative integer")
        result["beat"] = beat
    if "done" in result and "total" in result and result["done"] > result["total"]:
        raise WorkloadError("progress done must not exceed total")
    unit = value.get("unit")
    if unit is not None:
        if not isinstance(unit, str) or not re.fullmatch(r"[A-Za-z0-9_./:@-]{1,24}", unit):
            raise WorkloadError("invalid progress unit")
        result["unit"] = unit
    fraction = value.get("fraction")
    if fraction is not None:
        if (isinstance(fraction, bool) or not isinstance(fraction, (float, int))
                or not math.isfinite(fraction) or not 0 <= fraction <= 1):
            raise WorkloadError("progress fraction must be in [0, 1]")
        result["fraction"] = float(fraction)
    return result


CONTRACT_KEYS = {"max_silence_seconds", "min_interval_seconds", "max_per_period"}
DEFAULT_BUCKET = {"count": 12, "seconds": 60}


def progress_contract(value) -> dict:
    """What a handler promises about its progress, declared at enrolment (release manifest
    `progress_contract`) : the longest it may go without a semantic report, the shortest gap it
    keeps between writes, and the most reports it makes per period. The authority's per-attempt
    token bucket is sized from `max_per_period`."""
    if not isinstance(value, dict) or set(value) - CONTRACT_KEYS or "max_silence_seconds" not in value:
        raise WorkloadError("progress_contract needs max_silence_seconds and may carry min_interval_seconds, max_per_period")
    def number(key, low, high):
        x = value[key]
        if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) or not low <= x <= high:
            raise WorkloadError(f"progress_contract {key} must be in [{low}, {high}]")
        return x
    result = {"max_silence_seconds": number("max_silence_seconds", 30, 86400)}
    if "min_interval_seconds" in value:
        result["min_interval_seconds"] = number("min_interval_seconds", 0, 3600)
    if "max_per_period" in value:
        period = value["max_per_period"]
        if (not isinstance(period, dict) or set(period) != {"count", "seconds"}
                or any(isinstance(period[k], bool) or not isinstance(period[k], int) for k in period)
                or not 1 <= period["count"] <= 1000 or not 1 <= period["seconds"] <= 3600):
            raise WorkloadError("progress_contract max_per_period must be {count 1..1000, seconds 1..3600}")
        result["max_per_period"] = dict(period)
    return result


def progress_policy(value) -> dict:
    """Authority section `attempt_progress` (restart-only, like `limits`):
    {strict_contract: false, deadline_mode: "enforce", handlers: {id: {...contract, deadline_mode?}}}.
    `strict_contract` makes a handler release without a progress_contract refuse to stage (default
    permissive: the registry logs which handlers lack one). `deadline_mode` is what a
    submitter-supplied progress_deadline_seconds does: "enforce" fails the job (today's behaviour,
    the default), "report" only publishes `progress_verdict`. A limit derived from a handler's
    max_silence_seconds defaults to "report". A handler entry overrides both and may be flipped alone."""
    value = {} if value is None else value
    if not isinstance(value, dict) or set(value) - {"strict_contract", "deadline_mode", "handlers"}:
        raise WorkloadError("invalid attempt_progress policy")
    strict = value.get("strict_contract", False)
    mode = value.get("deadline_mode", "enforce")
    if not isinstance(strict, bool) or mode not in ("enforce", "report"):
        raise WorkloadError("invalid attempt_progress policy")
    handlers = {}
    for handler, entry in (value.get("handlers") or {}).items():
        name(handler, "handler")
        if not isinstance(entry, dict):
            raise WorkloadError("invalid attempt_progress handler entry")
        entry = dict(entry)
        entry_mode = entry.pop("deadline_mode", None)
        if entry_mode not in (None, "enforce", "report"):
            raise WorkloadError("invalid attempt_progress deadline_mode")
        handlers[handler] = progress_contract(entry) if entry else {}
        if entry_mode:
            handlers[handler]["deadline_mode"] = entry_mode
    return {"strict_contract": strict, "deadline_mode": mode, "handlers": handlers}


def activity(value) -> dict:
    """A worker's report that the attempt's log files grew since its last look: the one key
    `source`, always `log`. No text, no sizes, no worker clock; the authority stamps the time."""
    if value != {"source": "log"}:
        raise WorkloadError('activity must be {"source": "log"}')
    return {"source": "log"}


def input_objects(value) -> list[dict]:
    if not isinstance(value, list) or not 1 <= len(value) <= 128:
        raise WorkloadError("input_objects must contain between one and 128 objects")
    result = []
    names = set()
    total = 0
    for item in value:
        if not isinstance(item, dict) or set(item) != {"name", "digest", "size"}:
            raise WorkloadError("invalid input object")
        object_name = item.get("name")
        if (not isinstance(object_name, str) or len(object_name) > 240 or object_name.startswith("/")
                or any(part in ("", ".", "..") for part in object_name.split("/"))
                or not re.fullmatch(r"[A-Za-z0-9_.@+-]+(?:/[A-Za-z0-9_.@+-]+)*", object_name)):
            raise WorkloadError("invalid input object name")
        digest = item.get("digest")
        size = item.get("size")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise WorkloadError("input object digest must be SHA-256")
        if isinstance(size, bool) or not isinstance(size, int) or not 0 <= size <= 2 * 1024**3:
            raise WorkloadError("invalid input object size")
        if object_name in names:
            raise WorkloadError("duplicate input object name")
        names.add(object_name)
        total += size
        if total > 4 * 1024**3:
            raise WorkloadError("input objects exceed total byte limit")
        result.append(dict(name=object_name, digest=digest, size=size))
    return result


SCOPE_KEY = re.compile(r"[A-Za-z0-9_.:@-]{1,160}")


def scope_key(value) -> str:
    # No '/': the key travels as one URL path segment.
    if not isinstance(value, str) or not SCOPE_KEY.fullmatch(value):
        raise WorkloadError("invalid scope key")
    return value


def scope_lease(value, limits: Limits) -> float:
    if value is None:
        return float(limits.scope_lease_default_seconds)
    if (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)
            or not limits.scope_lease_min_seconds <= value <= limits.scope_lease_max_seconds):
        raise WorkloadError("scope lease_seconds must be in [%g, %g]" % (
            limits.scope_lease_min_seconds, limits.scope_lease_max_seconds))
    return float(value)


def scope_ref(value, limits: Limits) -> dict:
    if not isinstance(value, dict) or set(value) - {"key", "lease_seconds"} or "key" not in value:
        raise WorkloadError("scope must be {key, lease_seconds?}")
    result = {"key": scope_key(value["key"])}
    if "lease_seconds" in value:
        result["lease_seconds"] = scope_lease(value["lease_seconds"], limits)
    return result


def submission(value: dict, handlers: set[str], limits: Limits) -> dict:
    if not isinstance(value, dict):
        raise WorkloadError("submission must be an object")
    allowed = {"version", "key", "handler", "input_digest", "input_objects", "payload", "need",
               "admit", "selector", "labels", "estimate_seconds", "deadline", "priority",
               "locality_host", "retain", "environment", "handler_release", "scope",
               "max_queue_seconds", "progress_deadline_seconds", "max_attempt_seconds",
               "resource_profile", "delivery"}
    version = value.get("version")
    # Version 4 is version 3 plus work scopes and the opt-in deadlines; an authority that predates it
    # refuses a scoped submission loudly instead of ignoring the scope.
    if set(value) - allowed or version not in (1, 2, 3, 4) or (version == 1 and "input_objects" in value) \
            or (version not in (3, 4) and "environment" in value) \
            or (version != 4 and {"scope", "max_queue_seconds", "progress_deadline_seconds",
                                                 "max_attempt_seconds"} & set(value)):
        raise WorkloadError("unsupported workload schema or fields")
    handler = name(value.get("handler"), "handler")
    if handler not in handlers:
        raise WorkloadError("handler is not authorized", 403)
    digest = value.get("input_digest")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise WorkloadError("input_digest must be SHA-256")
    need = resources(value.get("need"))
    if not any(n > 0 for n in need.values()):
        raise WorkloadError("at least one resource must be requested")
    # Admission and execution are separate quantities: `admit` is what must be
    # free on a target before work starts, `need` is what the attempt may use.
    # A job that only requires two cores to make progress can still be allowed
    # to burst, so a host whose whole capacity equals `need` is not excluded.
    admit = None
    if value.get("admit") is not None:
        admit = resources(value.get("admit"))
        if set(admit) - set(need):
            raise WorkloadError("admit may only constrain dimensions that need declares")
        if any(quantity > need[key] for key, quantity in admit.items()):
            raise WorkloadError("admit must not exceed need in any dimension")
    estimate = value.get("estimate_seconds", 3600)
    if isinstance(estimate, bool) or not isinstance(estimate, (int, float)) or not 0 < estimate <= 86400:
        raise WorkloadError("estimate_seconds must be in (0, 86400]")
    deadline = value.get("deadline")
    if deadline is not None and (isinstance(deadline, bool)
            or not isinstance(deadline, (float, int)) or not math.isfinite(deadline) or deadline <= 0):
        raise WorkloadError("deadline must be a finite epoch time")
    priority = value.get("priority")
    if priority is not None and (isinstance(priority, bool) or not isinstance(priority, int)
                                 or not 0 <= priority <= 1_000_000):
        raise WorkloadError("priority must be an integer in [0, 1000000]")
    if not isinstance(value.get("payload", {}), dict) or not isinstance(value.get("retain", False), bool):
        raise WorkloadError("invalid payload or retain flag")
    job_labels = labels(value.get("labels", {}))
    if len(job_labels) > 16:
        raise WorkloadError("a submission carries at most 16 labels")
    if handler in limits.describe_required_handlers and not job_labels.get("describe", "").strip():
        raise WorkloadError("job_description_required: this handler's submissions must carry a non-empty "
                            "labels.describe saying what the job is for")
    if handler in limits.describe_required_handlers and not ORIGIN_PATTERN.match(job_labels.get("origin", "")):
        raise WorkloadError("job_origin_required: this handler's submissions must carry labels.origin "
                            "as agent|human|system:<short name> (advisory, not identity proof)")
    result = dict(version=version, key=name(value.get("key"), "key"), handler=handler,
                  input_digest=digest, payload=value.get("payload", {}), need=need,
                  selector=labels(value.get("selector", {})), estimate_seconds=estimate,
                  deadline=deadline, locality_host=value.get("locality_host"),
                  retain=value.get("retain", False))
    if 'resource_profile' in value:
        result['resource_profile'] = name(value['resource_profile'], 'resource profile')
    if 'delivery' in value:
        from .build_delivery import validate_delivery
        result['delivery'] = validate_delivery(value['delivery'])
        if 'resource_profile' not in result:
            raise WorkloadError('build delivery requires a resource profile')
    if "handler_release" in value:
        release = value['handler_release']
        if not isinstance(release, dict) or release.get('selection') not in ('default', 'exact'):
            raise WorkloadError('handler_release_intent_invalid')
        if release['selection'] == 'default' and set(release) != {'selection'}:
            raise WorkloadError('handler_release_intent_invalid')
        if release['selection'] == 'exact':
            digest_value = release.get('release_digest')
            if (set(release) != {'selection', 'release_digest'} or not isinstance(digest_value, str) or
                    not re.fullmatch(r'[0-9a-f]{64}', digest_value)):
                raise WorkloadError('handler_release_intent_invalid')
        result['handler_release_intent'] = dict(release)
    # `labels.owner` is reserved for the end user's owner string and is
    # authorized at the HTTP boundary against the caller's delegate_prefix,
    # exactly as /fleet/admit refuses an owner outside a delegating principal.
    # Keeping the key out when absent preserves legacy idempotency bytes.
    if job_labels:
        result["labels"] = job_labels
    # Preserve the canonical bytes of legacy idempotency requests that omitted
    # priority. Placement treats an absent field as zero.
    if priority is not None:
        result["priority"] = priority
    # Absent means "admit at need", which is the behavior every existing caller
    # already has; keeping the key out preserves their idempotency bytes.
    if admit is not None:
        result["admit"] = admit
    if version == 4:
        for field_, low in (("max_queue_seconds", 30), ("progress_deadline_seconds", 30)):
            if field_ in value:
                seconds = value[field_]
                if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) \
                        or not low <= seconds <= 86400:
                    raise WorkloadError(f"{field_} must be in [{low}, 86400]")
                result[field_] = seconds
    if "max_attempt_seconds" in value:
        # A submitter may only lower the authority's bound for this handler, never raise it.
        seconds, source = limits.attempt_ceiling(handler)
        asked = value["max_attempt_seconds"]
        if isinstance(asked, bool) or not isinstance(asked, (int, float)) or not 30 <= asked <= seconds:
            raise WorkloadError(f"max_attempt_seconds must be in [30, {seconds:g}]: the authority's {source} "
                                "wall-clock bound for this handler; a submission can only lower it")
        result["max_attempt_seconds"] = asked
    if "scope" in value:
        result["scope"] = scope_ref(value["scope"], limits)
    elif handler in limits.scope_required_handlers:
        raise WorkloadError("scope_required: this handler's submissions must name a scope", 400)
    if version == 2 or (version in (3, 4) and "input_objects" in value):
        result["input_objects"] = input_objects(value.get("input_objects", []))
    if version in (3, 4) and "environment" in value:
        reference = value["environment"]
        if (not isinstance(reference, dict) or set(reference) != {"reuse", "key"} and
                set(reference) != {"reuse", "handle"} or reference.get("reuse") != "prefer"):
            raise WorkloadError("environment must name exactly one key or handle with reuse=prefer")
        if "key" in reference:
            result["environment"] = {"key": name(reference["key"], "environment key"), "reuse": "prefer"}
        else:
            handle = reference.get("handle")
            if not isinstance(handle, str) or not re.fullmatch(r"[a-f0-9]{32}", handle):
                raise WorkloadError("invalid environment handle")
            result["environment"] = {"handle": handle, "reuse": "prefer"}
    if result["locality_host"] is not None:
        name(result["locality_host"], "locality_host")
    encode(result, limits.record_bytes)
    return result


def identity(value: dict) -> str:
    return hashlib.sha256(encode(value).encode()).hexdigest()
