"""Guard a *requester* router archive update on Linux.

Used only by harmony-router-rollout.sh. The requester has one TCP listener
and no model units. A connection from this router to another host is not a
local reader. Serving processes must use the host broker's drain instead.
"""
from __future__ import annotations

import ctypes
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request

MAX_BYTES = 64 << 20
MAX_ENTRIES = 4096
PORT = 8188
SERVICE = "harmony-router.service"
ROUTER = Path("node-py/examples/harmony-llm")
UNIT = ROUTER / "systemd/router" / SERVICE
HANDOFF = ROUTER / "requester_listener.py"
PROTOCOL = "exec-v1"


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def signature(files):
    digest = hashlib.sha256()
    for name, value in sorted(files.items()):
        digest.update(name.encode() + b"\0" + value)
    return digest.hexdigest()


def unpack(data, dest=None):
    """Only ordinary files below node-py, with bounded content and count."""
    require(0 < len(data) <= MAX_BYTES, "invalid archive size")
    files = {}
    size = 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
        for i, entry in enumerate(tar):
            path = Path(entry.name)
            require(i < MAX_ENTRIES and path.parts[:1] == ("node-py",) and
                    ".." not in path.parts, "unexpected archive entry")
            if entry.isdir():
                continue
            size += entry.size
            require(entry.isfile() and 0 <= entry.size <= size <= MAX_BYTES and
                    str(path) not in files, "unsupported archive content")
            body = tar.extractfile(entry).read()
            files[str(path)] = hashlib.sha256(body).digest()
            if dest is not None:
                target = dest / path
                target.parent.mkdir(exist_ok=True, parents=True)
                with target.open("xb") as output:
                    output.write(body)
                target.chmod(0o755 if entry.mode & 0o111 else 0o644)
    require(str(UNIT) in files and str(ROUTER / "router.py") in files, "incomplete archive")
    return signature(files)


def installed(src):
    require({p.name for p in src.iterdir()} == {"node-py", ".archive-rev"},
            "unexpected content in router installation")
    files = {}
    size = 0
    # Fail on unreadable subdirectories. Never follow a symlink on a live tree.
    def fail(error):
        raise error
    for root, dirs, names in os.walk(src / "node-py", onerror=fail):
        for name in dirs + names:
            path = Path(root) / name
            require(not path.is_symlink(), "unexpected link in router source")
            if path.is_dir() or (path.parent.name == "__pycache__" and path.suffix == ".pyc"):
                continue
            size += path.stat().st_size
            require(path.is_file() and size <= MAX_BYTES and len(files) < MAX_ENTRIES,
                    "unexpected router source size or type")
            files[str(path.relative_to(src))] = hashlib.sha256(path.read_bytes()).digest()
    return signature(files)


def reader_state(pid, port=None):
    """Inspect both the listen backlog and accepted connections, including
    an inactive stream. An empty or ambiguous listener is an error."""
    if port is None:
        port = PORT
    proc = Path("/proc") / str(pid)
    listener = None
    busy = False
    for table in ("tcp", "tcp6"):
        rows = (proc / "net" / table).read_text().splitlines()
        require(rows and "local_address" in rows[0], "unreadable TCP table")
        for line in rows[1:]:
            fields = line.split()
            host, number = fields[1].split(":")
            if int(number, 16) != port:
                continue
            if fields[3] == "0A":  # TCP_LISTEN
                require(host == "0100007F" and listener is None, "unexpected listener")
                listener = "socket:[" + fields[9] + "]"
                busy |= int(fields[4].split(":")[1], 16) > 0
            elif fields[3] != "06":  # TIME_WAIT has no live handler
                busy = True
    require(listener, "requester listener is absent")
    for fd in (proc / "fd").iterdir():
        try:
            if os.readlink(fd) == listener:
                return busy, listener
        except FileNotFoundError:
            # A different descriptor may have closed during the scan.
            continue
    raise RuntimeError("listener owner changed")


def reader_busy(pid, port=None):
    return reader_state(pid, port)[0]


def await_quiet(pid, verify, wait_s, *, port=None, quiet_s=2.0):
    """Keep the final check on this host, after transfer and validation."""
    deadline = time.monotonic() + wait_s
    since = None
    while time.monotonic() < deadline:
        if reader_busy(pid, port):
            since = None
        elif since is None:
            since = time.monotonic()
        elif time.monotonic() - since >= quiet_s:
            verify()
            if not reader_busy(pid, port) and time.monotonic() < deadline:
                return
            since = None
        time.sleep(0.2)
    raise RuntimeError("busy through deadline, archive unchanged")


def exchange(a, b):
    # Both entries already exist, on the same filesystem. The old source
    # remains available until the new service has supplied its evidence.
    fn = ctypes.CDLL(None, use_errno=True).renameat2
    if fn(-100, os.fsencode(a), -100, os.fsencode(b), 2) != 0:
        raise OSError(ctypes.get_errno(), "router archive exchange failed")


def active_pid():
    result = subprocess.check_output(
        ["systemctl", "--user", "show", SERVICE, "-p", "MainPID", "-p", "ActiveState",
         "-p", "NeedDaemonReload"], timeout=4, text=True)
    fields = dict(line.split("=", 1) for line in result.splitlines())
    require(fields["ActiveState"] == "active" and fields["NeedDaemonReload"] == "no"
            and int(fields["MainPID"]) > 1, "unexpected router service state")
    return int(fields["MainPID"])


def health(rev, name, fleet, region, *, previous=None):
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=4) as response:
        h = json.loads(response.read(8192))
    require(h.get("status") == "ok" and h.get("role") == "router" and h.get("units") == {}
            and h.get("router_id") == "router-" + name and h.get("contract") == 1
            and (h.get("revision") == rev or previous is not None and h.get("revision") == previous)
            and h.get("fleet_url") == fleet and (h.get("region") or "") == region,
            "requester identity or contract mismatch")
    return h


def settings(name, fleet, region, rev):
    return (f"HARMONY_LLM_FLEET_URL={fleet}\nLIVESTACK_NODE_REGION={region}\n"
            f"HARMONY_ROUTER_HOST=127.0.0.1\nHARMONY_ROUTER_PORT={PORT}\n"
            f"HARMONY_ROUTER_ID=router-{name}\nHARMONY_DEMAND_LOG_AGE_DAYS=21\n"
            f"HARMONY_ROUTER_REV={rev}\n")


def verify_tree(src, rev, digest):
    require(not (src / "node-py").is_symlink() and not (src / ".archive-rev").is_symlink()
            and (src / ".archive-rev").read_text().strip() == rev and installed(src) == digest,
            "archive revision or content changed")

def apply(name, fleet, region, prior, rev, prior_sig, new_sig, data, *, check=False):
    import fcntl
    home = Path.home()
    base = home / ".local/share/harmony-router"
    src = base / "src"
    env = home / ".config/harmony-router/env"
    unit = home / ".config/systemd/user" / SERVICE
    retained = base / "activation-recovery"
    require(sys.platform == "linux" and not (base.parent / "harmony-fleetd").exists(),
            "expected a Linux archive requester without fleetd")
    for path in (base, src, env, unit):
        require(path.resolve(strict=True) == path and path.stat().st_uid == os.getuid(),
                "refusing unmanaged installation")
    lock = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
    handle = None
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        require(not retained.exists() and not retained.is_symlink(), "prior recovery pending")
        pid = active_pid()
        current = (src / ".archive-rev").read_text().strip()
        require(current in (prior, rev), "unexpected active revision")
        digest = prior_sig if current == prior else new_sig
        require(unit.read_bytes() == (src / UNIT).read_bytes(), "unexpected unit definition")
        old_env = settings(name, fleet, region, current)
        def verify():
            require(active_pid() == pid and (Path("/proc") / str(pid) / "cwd").resolve()
                    == src / ROUTER, "running installation changed")
            require(unit.read_bytes() == (src / UNIT).read_bytes() and env.read_text() == old_env,
                    "routing settings or launcher changed")
            verify_tree(src, current, digest)
        verify()
        _, listener = reader_state(pid)
        state = health(current, name, fleet, region)
        preserve = (src / HANDOFF).is_file()
        require(state.get("listener_handoff") == (PROTOCOL if preserve else None),
                "unexpected requester handoff capability")
        if current == rev:
            print("CHANGED: no changes")
            return
        with tempfile.TemporaryDirectory(prefix="stage-", dir=base) as staging:
            work = Path(staging)
            candidate = work / "src"
            require(unpack(data, candidate) == new_sig, "source transfer mismatch")
            (candidate / ".archive-rev").write_text(rev + "\n")
            require(unit.read_bytes() == (candidate / UNIT).read_bytes(),
                    "guarded updates cannot change the service")
            verify_tree(candidate, rev, new_sig)
            python = base / "venv/bin/python"
            supports = (candidate / HANDOFF).is_file()
            require(not preserve or supports, "candidate cannot preserve requester listener")
            if preserve:
                require(hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"),
                        "requester handoff requires a PID descriptor")
                handle = os.pidfd_open(pid)
                verify()
            probe = "import router,sys; ok = router.fr.ROUTE_CONTRACT == 1"
            if supports:
                probe += f"; ok = ok and router.requester_listener.PROTOCOL == {PROTOCOL!r}"
            subprocess.run([str(python), "-B", "-c", probe + "; sys.exit(0 if ok else 1)"],
                           env={**os.environ, "PYTHONPATH": str(candidate / "node-py")},
                           cwd=candidate / ROUTER, check=True, timeout=20,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            print("Guard mode: " + ("retain loopback listener" if preserve else
                                    "legacy restart, brief connection gap possible"), flush=True)
            if check:
                print("Guard preflight passed, active service unchanged")
                return
            new_env = work / "env"
            new_env.write_text(settings(name, fleet, region, rev))
            new_env.chmod(env.stat().st_mode & 0o777)
            print("Guard preflight passed, awaiting a quiet requester", flush=True)
            await_quiet(pid, verify, 420)
            require(reader_state(pid) == (False, listener), "listener busy or changed at activation")
            exchange(src, candidate)
            try:
                exchange(env, new_env)
            except BaseException:
                exchange(src, candidate)
                raise
            try:
                if preserve:
                    signal.pidfd_send_signal(handle, signal.SIGUSR2)
                else:
                    subprocess.run(["systemctl", "--user", "restart", SERVICE], check=True, timeout=60)
                deadline = time.monotonic() + 45
                while True:
                    try:
                        new = health(rev, name, fleet, region, previous=current if preserve else None)
                        if new["revision"] == rev:
                            break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise
                    require(time.monotonic() < deadline, "requester failed to activate before deadline")
                    time.sleep(0.5)
                require(new.get("listener_handoff") == (PROTOCOL if supports else None),
                        "new requester lacks expected listener capability")
                new_pid = active_pid()
                _, current_listener = reader_state(new_pid)
                if preserve:
                    require(pid == new_pid and listener == current_listener,
                            "requester process or listener changed during handoff")
                else:
                    require(pid != new_pid, "requester process did not change")
                require((Path("/proc") / str(new_pid) / "cwd").resolve() == src / ROUTER,
                        "wrong requester working directory")
                verify_tree(src, rev, new_sig)
            except BaseException:
                # Keep one exact source and settings pair for diagnosis.
                # Never issue a second restart over new readers.
                work.rename(retained)
                raise
            print("CHANGED: guarded archive rev=" + rev)
    finally:
        if handle is not None:
            os.close(handle)
        os.close(lock)


def send(target, name, fleet, region, prior, rev, check):
    require(target != "local" and re.fullmatch(r"[\w.][\w.@-]*(?:#\d+)?", target),
            "expected one archive SSH destination")
    require(re.fullmatch(r"https?://[\w.:-]+/?", fleet), "invalid fleet endpoint")
    require(all(re.fullmatch("[0-9a-f]{40}", v) for v in (prior, rev)), "full revisions required")
    def archive(pin):
        return subprocess.check_output(["git", "-C", str(Path(__file__).resolve().parents[1]),
                                        "archive", pin, "node-py"], timeout=30)
    old = unpack(archive(prior))
    data = archive(rev)
    new = unpack(data)
    host, _, port = target.partition("#")
    remote = shlex.join(["python3", "-c", Path(__file__).read_text(), "apply",
                         name, fleet, region, prior, rev, old, new, check])
    return subprocess.run(["ssh", "-T", "-C", "-p", port or "22", "-o", "BatchMode=yes",
                           "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=15", host,
                           remote], input=data, timeout=590).returncode


if __name__ == "__main__":
    try:
        require(sys.argv[-1] in ("check", "activate"), "invalid activation mode")
        if sys.argv[1] == "apply":
            raw = sys.stdin.buffer.read(MAX_BYTES + 1)
            apply(*sys.argv[2:-1], raw, check=sys.argv[-1] == "check")
        elif sys.argv[1] == "send":
            sys.exit(send(*sys.argv[2:]))
        else:
            raise RuntimeError("unexpected invocation")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, tarfile.TarError) as exc:
        detail = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        print("FAILED: guarded router rollout: " + detail, file=sys.stderr)
        sys.exit(1)
