"""Bounded, read-only lease evidence for fit advice. No placement side effects."""

import asyncio
import http.client
import json
import threading
from typing import Mapping, Optional
from urllib.parse import urlsplit

from .device_leases import ACTIVE_STATES

MAX_HOSTS = 4
MAX_REPLY = 128 * 1024
TIMEOUT_S = 4.0
_readers = threading.BoundedSemaphore(MAX_HOSTS)


def _states(host, rows) -> Optional[dict]:
    """An incomplete active set cannot clear a device. Keep no lease identities."""
    if not isinstance(rows, list):
        return None
    states = {}
    for row in rows:
        if not isinstance(row, Mapping) or row.get("state") not in ACTIVE_STATES:
            return None
        card = row.get("device_id")
        if not isinstance(card, str) or not card.startswith(host + "/") or card in states:
            return None
        states[card] = row["state"]
    return states


def for_host(view: Mapping, host: str) -> Optional[dict]:
    if view.get("dispatch") is True and view.get("vantage_host") == host:
        return _states(host, view.get("device_leases"))
    return view.get("plan_lease_states", {}).get(host)


def _read(host, base):
    return read_lease_states(host, base, timeout_s=TIMEOUT_S)


def read_lease_states(host, base, *, timeout_s):
    """Validated active states only. None signals incomplete evidence."""
    # Only a named, operator-configured broker origin can be contacted.
    # http.client neither follows redirects nor consults environment proxies.
    if not _readers.acquire(blocking=False):
        return None
    try:
        url = urlsplit(base)
        if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                or url.path not in ("", "/") or url.fragment or url.query):
            return None
        client = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        connection = client(url.hostname, url.port, timeout=timeout_s)
        try:
            connection.request("GET", "/yakgrid/device-leases")
            with connection.getresponse() as response:
                if response.status != 200:
                    return None
                raw = response.read(MAX_REPLY + 1)
                if len(raw) > MAX_REPLY:
                    return None
                doc = json.loads(raw)
                return _states(host, doc.get("device_leases")) if isinstance(doc, dict) else None
        finally:
            connection.close()
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        return None
    finally:
        _readers.release()


async def with_owner_reads(view, hosts, peers):
    """One lookup per targeted host in a batch, bounded across all requests.

    The semaphore is held by the reader even if a slow peer outlasts the
    request's wall clock. A missing result is always explicitly unverified.
    """
    if peers is None or not hosts:
        return view
    pending = {}
    targets = set(hosts)
    for entry in peers():
        host, sep, base = entry.partition("=")
        if sep and host in targets and len(pending) < MAX_HOSTS and host not in pending:
            pending[host] = base

    async def read(host, base):
        try:
            return await asyncio.wait_for(asyncio.to_thread(_read, host, base), TIMEOUT_S)
        except asyncio.TimeoutError:
            return None

    answers = await asyncio.gather(*(read(h, base) for h, base in pending.items()))
    return {**view, "plan_lease_states": dict(zip(pending, answers))}
