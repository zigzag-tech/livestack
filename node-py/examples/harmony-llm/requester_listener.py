"""Retain one requester listener through a guarded Linux archive exchange."""
from __future__ import annotations

import os
from pathlib import Path
import re
import signal
import socket
import sys

PROTOCOL = "exec-v1"
FD_ENV = "YAKGRID_ROUTER_INHERITED_LISTENER"
WORK = Path("node-py/examples/yakgrid-llm")
active = False


def managed(hosts, public, revision):
    """Only the single-loopback, service-managed archive. Refuse an orphan fd."""
    base = Path.home() / ".local/share/yakgrid-router"
    src = base / "src"
    if (sys.platform == "linux" and not public and hosts == ["127.0.0.1"]
            and re.fullmatch("[0-9a-f]{40}", revision)
            and Path(sys.executable) == base / "venv/bin/python"
            and sys.argv == ["router.py"] and Path.cwd() == src / WORK
            and not (base.parent / "yakgrid-fleetd").exists()
            and (src / ".archive-rev").is_file()
            and (src / ".archive-rev").read_text().strip() == revision):
        return base
    if FD_ENV in os.environ:
        raise RuntimeError("inherited listener outside the managed requester")
    return None


def _inherited(fd, port):
    if not fd.isdecimal() or int(fd) < 3:
        raise ValueError("invalid inherited listener descriptor")
    sock = socket.socket(fileno=int(fd))
    try:
        sock.set_inheritable(False)
        if (sock.family != socket.AF_INET or sock.type != socket.SOCK_STREAM
                or sock.getsockname() != ("127.0.0.1", port)
                or not sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)):
            raise ValueError("unexpected inherited listener")
        return sock
    except BaseException:
        sock.close()
        raise


def _exchange(base, current):
    """A signal alone is insufficient. Both atomic exchanges must have run."""
    import fcntl
    src = base / "src"
    # The old program still runs in the former directory, which may only
    # have moved to the guard's staging area on this same filesystem.
    old = Path.cwd()
    staging = old.parents[3]
    if (staging.parent != base or not staging.name.startswith("stage-")
            or old != staging / "src" / WORK or (src / WORK).resolve() != src / WORK):
        return None
    lock = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return None
        except BlockingIOError:
            pass  # The installer holds the exclusive archive lock.
        revision = (src / ".archive-rev").read_text().strip()
        if not re.fullmatch("[0-9a-f]{40}", revision) or revision == current:
            return None
        old_env = (staging / "env").read_text()
        new_env = (Path.home() / ".config/yakgrid-router/env").read_text()
        before = "YAKGRID_ROUTER_REV=" + current + "\n"
        if (old_env.count(before) != 1 or
                old_env.replace(before, "YAKGRID_ROUTER_REV=" + revision + "\n") != new_env):
            return None
        return revision
    finally:
        os.close(lock)


def run(server, base, revision, bind):
    """Uvicorn owns a duplicate. The original keeps the listen queue alive."""
    global active
    inherited = os.environ.pop(FD_ENV, None)
    listener = bind() if inherited is None else _inherited(inherited, server.config.port)
    upgrade = None

    def handoff(_signum, _frame):
        nonlocal upgrade
        if server.should_exit or upgrade:
            return
        try:
            upgrade = _exchange(base, revision)
        except OSError:
            upgrade = None
        if not upgrade:
            os.write(2, b"[yakgrid-router] handoff refused, no guarded exchange\n")
            return
        server.should_exit = True

    with listener:
        previous = signal.signal(signal.SIGUSR2, handoff)
        active = True
        try:
            with listener.dup() as accepting:
                server.run(sockets=[accepting])
        finally:
            active = False
            signal.signal(signal.SIGUSR2, previous)
        if not upgrade:
            return
        if _exchange(base, revision) != upgrade:
            raise RuntimeError("guarded archive changed while draining")
        os.chdir(base / "src" / WORK)
        env = {**os.environ, "YAKGRID_ROUTER_REV": upgrade, FD_ENV: str(listener.fileno())}
        listener.set_inheritable(True)
        os.execve(sys.executable, [sys.executable, "-B", "router.py"], env)
