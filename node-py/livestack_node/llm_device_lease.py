"""Bounded local placement evidence for attached LLM nodes."""

from concurrent.futures import Future, TimeoutError
import logging
import os
import threading
import time
from urllib.parse import urlsplit

from .fleet_fit_leases import read_lease_states

_LOG = logging.getLogger(__name__)
_PROBE_S = .35
_REFRESH_S = 1.0


def local_lease_probe(kind, candidates):
    """Only an explicitly configured, local authority can speak for these devices."""
    base = os.environ.get("LIVESTACK_BROKER_URL", "").partition(",")[0].strip()
    if kind != "llm" or not base or not candidates:
        return None
    try:
        origin = urlsplit(base)
        if origin.hostname not in ("127.0.0.1", "::1", "localhost"):
            return None
    except ValueError:
        return None
    cards = frozenset(candidates)
    host = candidates[0].partition("/")[0]
    if not host or any(not card.startswith(host + "/") or card.endswith("/cpu") for card in cards):
        return None
    return _LeaseProbe(host, cards, base)


class _LeaseProbe:
    """Keep one read per facade even if the local endpoint outlives discovery.

    Do not ask the aggregate fleet. That path calls this handler itself.
    """

    def __init__(self, host, cards, base):
        self.host = host
        self.cards = cards
        self.base = base
        self.lock = threading.Lock()
        self.read = None
        self.started = 0.

    def _observe(self, future, deadline):
        result = "unavailable"
        try:
            states = read_lease_states(self.host, self.base, timeout_s=_PROBE_S)
            if states is not None and time.monotonic() <= deadline:
                result = "reserved" if self.cards.issubset(states) else "clear"
        except Exception as exc:
            # No URLs or broker replies in diagnostics.
            _LOG.warning("device lease probe failed (%s)", type(exc).__name__)
        finally:
            future.set_result(result)

    def state(self):
        with self.lock:
            now = time.monotonic()
            if self.read is None or (self.read.done() and now - self.started >= _REFRESH_S):
                self.started = now
                self.read = Future()
                reader = threading.Thread(target=self._observe, args=(self.read, now + _PROBE_S),
                                          name="local-lease-observation", daemon=True)
                try:
                    reader.start()
                except RuntimeError:
                    self.read.set_result("unavailable")
            read, deadline = self.read, self.started + _PROBE_S
        try:
            return read.result(timeout=max(0., deadline - time.monotonic()))
        except TimeoutError:
            return "unavailable"

    def project(self, out):
        status = self.state()
        out["device_lease_state"] = status
        if status != "clear":
            out["device_busy"] = "device_reserved" if status == "reserved" else "lease_state_unavailable"
            out["ready"] = False
            out["detail"] = out["device_busy"]
