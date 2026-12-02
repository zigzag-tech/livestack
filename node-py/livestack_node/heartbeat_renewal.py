"""Retry transport failures only within a previously acknowledged lease lifetime."""
import time
import urllib.error


RPC_SECONDS = 5
RETRY_SECONDS = 20
EXPIRY_GUARD_SECONDS = 10
TTL_SECONDS = 120


def renew(post, url, acknowledged_deadline, *, cancelled=lambda: False,
          monotonic=None, sleep=None):
    monotonic = monotonic or time.monotonic
    sleep = sleep or time.sleep
    retry_end = monotonic() + RETRY_SECONDS
    if acknowledged_deadline is not None:
        retry_end = min(retry_end, acknowledged_deadline - EXPIRY_GUARD_SECONDS)
    while True:
        if cancelled():
            raise InterruptedError('lease renewal interrupted')
        started = monotonic()
        if acknowledged_deadline is not None and started + RPC_SECONDS + EXPIRY_GUARD_SECONDS > acknowledged_deadline:
            raise TimeoutError('previously acknowledged lease lifetime is insufficient')
        try:
            result = post(url, {'ttl_seconds': TTL_SECONDS})
        except (TimeoutError, ConnectionError, urllib.error.URLError) as exc:
            if cancelled():
                raise InterruptedError('lease renewal interrupted') from exc
            # An HTTP response is authoritative, including denials and errors.
            # A transport timeout is ambiguous: retain only the old deadline.
            if (isinstance(exc, urllib.error.HTTPError) or acknowledged_deadline is None
                    or cancelled() or monotonic() + 1 + RPC_SECONDS > retry_end):
                raise
            sleep(1)
            continue
        if result.get('ok') is True:
            # Request-start time is conservative even when the broker responds late.
            return result, started + TTL_SECONDS
        return result, acknowledged_deadline
