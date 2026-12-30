"""Small stdlib filesystem helpers shared by worker state writers (Python 3.9+)."""
import os


def fsync_dir(path):
    """fsync a directory after an atomic `os.replace` so the rename survives power loss on POSIX.

    Windows cannot open a directory with `os.open` (raises PermissionError/EACCES regardless of ACL)
    and NTFS journals the rename itself: on `os.name == 'nt'` this is a deliberate no-op, matching
    `input_cache` and `WorkerJournal._sync`.
    """
    if os.name == 'nt':
        return
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
