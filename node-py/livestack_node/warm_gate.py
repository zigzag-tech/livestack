"""Cross-process fence between provider model loading and exclusive GPU jobs."""
from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import stat
import time


class WarmBusyError(RuntimeError):
    pass


@contextmanager
def gate(device_id, *, exclusive=False, wait_seconds=0):
    if not isinstance(device_id, str) or not device_id:
        raise ValueError('canonical device id required')
    directory = Path(os.environ.get('HARMONY_WARM_FENCE_DIR',
        f'/run/user/{os.geteuid()}/harmony-warm-fences'))
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_uid != os.geteuid():
        raise ValueError('owned private warm fence directory required')
    path = directory / (hashlib.sha256(device_id.encode()).hexdigest() + '.lock')
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError('owned regular warm fence required')
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise WarmBusyError('device model startup or exclusive work holds the warm fence') from None
                time.sleep(min(.1, max(0, deadline - time.monotonic())))
        yield
    finally:
        os.close(fd)
