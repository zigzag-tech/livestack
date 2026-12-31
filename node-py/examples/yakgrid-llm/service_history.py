"""Service observations behind a local batch queue's short-response estimates."""
from collections import OrderedDict, deque
from contextlib import contextmanager
import logging
import math
import secrets
import threading
import time


def _limit(body):
    # Keep the cohort exact. In particular a stream can be held open by its
    # reader, and a batch does not have a single response-length limit.
    if not isinstance(body, dict) or body.get("stream", False) is not False:
        return None
    if any(type(body.get(k, 1)) is not int or body.get(k, 1) != 1 for k in ("n", "best_of")):
        return None
    if "n_predict" in body or ("max_tokens" in body and "max_completion_tokens" in body):
        return None
    tokens = body.get("max_completion_tokens", body.get("max_tokens"))
    return tokens if type(tokens) is int and 1 <= tokens <= 256 else None


class ServiceHistory:
    """A finite, process-local sample of elapsed slot times. Never holds a request."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._groups = OrderedDict()
        self._pending = {}
        self._lock = threading.Lock()

    def _recent(self, key, now):
        observed = self._groups.get(key)
        if observed is not None:
            while observed and now - observed[0][0] >= 3600:
                observed.popleft()
            if not observed:
                del self._groups[key]
                return None
        return observed

    @staticmethod
    def _median_seconds(ordered):
        return ordered[(len(ordered) - 1) // 2]

    @contextmanager
    def routed_question(self, enabled):
        """Join a validated classifier answer to its one completed local slot.

        The caller can repeat a request ID. Give each loopback call its own
        receipt, never sent to the engine or retained in demand records.
        """
        if not enabled:
            yield None
            return
        ticket = secrets.token_hex(16)
        with self._lock:
            admitted = len(self._pending) < 64 and ticket not in self._pending
            if admitted:
                self._pending[ticket] = None
        if not admitted:
            logging.getLogger(__name__).warning("classifier service observation unavailable: receipt capacity")
            yield None
            return
        valid = False
        try:
            yield ticket
            valid = True
        finally:
            with self._lock:
                sample = self._pending.pop(ticket)
                if valid and sample:
                    unit, duration = sample
                    self._append((unit, 1, "routed"), self._clock(), duration)

    def pending_question(self, receipt):
        """Only an outstanding single-question loopback can justify this wait."""
        if not isinstance(receipt, str) or len(receipt) != 32:
            return False
        with self._lock:
            return receipt in self._pending and self._pending[receipt] is None

    def classifier_observation(self, unit, revision, *, wall=None):
        return self._observation((unit, 1, "routed"), revision, wall,
                                 "routed_single_classifier", self._median_seconds)

    def generation_observation(self, unit, revision, *, wall=None):
        return self._observation((unit, 200, "warm_bounded", revision), revision, wall,
                                 "routed_bounded_200", lambda rows: rows[math.ceil(.9 * len(rows)) - 1])

    def _observation(self, key, revision, wall, cohort, estimate):
        """A new inventory read cannot renew old samples."""
        with self._lock:
            now = self._clock()
            rows = self._recent(key, now)
            if not rows or len(rows) < 12:
                return None
            age = now - rows[-1][0]
            if age < 0 or age >= 900:
                return None
            # A published observation expires no later than its oldest input.
            ttl = min(900, 3600 - (rows[-1][0] - rows[0][0]))
            return {"value": estimate(sorted(s for _, s in rows)),
                    "sample_count": len(rows), "measured_at": (time.time() if wall is None else wall) - age,
                    "ttl_s": ttl, "cohort": cohort, "model_revision": revision}

    def quote(self, unit, body, decode_s, *, classifier=False):
        limit = _limit(body)
        single_label = classifier and limit == 1
        observed = []
        if limit is not None:
            with self._lock:
                rows = self._recent((unit, limit, single_label), self._clock())
                if rows:
                    observed = [duration for _, duration in rows]
        seconds = decode_s
        source = "decode_bound" if decode_s is not None else "queue_default"
        if (len(observed) >= 12 and decode_s is not None
                and math.isfinite(decode_s) and decode_s > 0):
            observed.sort()
            tail = observed[math.ceil(0.9 * len(observed)) - 1]
            if decode_s > 2 * tail:
                seconds, source = tail, "short_duration"
            elif single_label:
                # Prompt processing can dominate one-token classification.
                # Bound the impact of head-of-line stalls on the next quote.
                # This queue's own forecast stays within 5 s: a 30 s cap was no better on
                # held-out calls (openspec measure-single-classifier-routing). What the
                # ROUTER reads above is uncapped: 5 s for a 20 s host won it the call.
                median = min(5.0, self._median_seconds(observed))
                if median > 2 * decode_s:
                    seconds, source = median, "classifier_duration"
        price = {"source": source, "samples": len(observed), "limit": limit,
                 "decode_s": decode_s, "seconds": seconds}
        if single_label:
            price["classifier"] = True
        return price

    def observe(self, unit, price, duration, *, receipt=None, warm_bounded_tokens=None, revision=None):
        """Record a local completion. Return whether it entered the warm text cohort."""
        limit = price.get("limit")
        if limit is None or not math.isfinite(duration) or duration <= 0:
            return False
        key = (unit, limit, price.get("classifier") is True and limit == 1)
        with self._lock:
            now = self._clock()
            self._append(key, now, duration)
            if key[2] and receipt in self._pending:
                # Duplicate slot observations make the measurement ambiguous.
                self._pending[receipt] = (unit, duration) if self._pending[receipt] is None else ()
            if (type(limit) is int and limit == 200 and type(warm_bounded_tokens) is int
                    and 0 < warm_bounded_tokens <= limit and isinstance(revision, str) and revision.strip()):
                self._append((unit, limit, "warm_bounded", revision), now, duration)
                return True
            return False

    def _append(self, key, now, duration):
        samples = self._recent(key, now)
        if samples is None:
            if len(self._groups) >= 64:
                self._groups.popitem(last=False)
            samples = self._groups[key] = deque(maxlen=96)
        samples.append((now, max(0.001, duration)))
        self._groups.move_to_end(key)
