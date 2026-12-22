"""Exercise the kernel and file checks on isolated sockets and an archive.

Neither an idle deployment nor a real restart can safely create wrong-PID,
corrupt-source or new-reader-at-cutover conditions on a shared router.
"""
import importlib.util
import io
import os
from pathlib import Path
import socket
import subprocess
import sys
import tarfile

import pytest

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux requester guard")
ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("guard", ROOT / "scripts/guard_router_archive.py")
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)


@pytest.fixture
def listener():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        yield sock


def test_incoming_backlog_reader_and_unrelated_upstream(listener):
    address = listener.getsockname()
    pid, port = os.getpid(), address[1]
    assert not guard.reader_busy(pid, port)
    with pytest.raises(RuntimeError, match="listener owner changed"):
        guard.reader_busy(os.getppid(), port)
    with socket.create_connection(address) as client:
        assert guard.reader_busy(pid, port)  # not yet accepted
        accepted, _ = listener.accept()
        with accepted:
            client.sendall(b"hello")
            assert accepted.recv(32) == b"hello"
            assert guard.reader_busy(pid, port)  # idle WebSocket or HTTP keep-alive
            with pytest.raises(RuntimeError, match="busy"):
                guard.await_quiet(pid, lambda: pytest.fail("cutover"), .1, port=port, quiet_s=.01)
    with socket.socket() as upstream:
        upstream.bind(("127.0.0.1", 0))
        upstream.listen()
        with socket.create_connection(upstream.getsockname()):
            guard.await_quiet(pid, lambda: None, 2, port=port, quiet_s=.01)


def test_caller_arrives_during_last_validation(listener):
    readers = []
    try:
        with pytest.raises(RuntimeError, match="busy"):
            guard.await_quiet(os.getpid(), lambda: readers.append(socket.create_connection(
                listener.getsockname())), .6, port=listener.getsockname()[1], quiet_s=.01)
        assert len(readers) == 1
    finally:
        for reader in readers:
            reader.close()


def test_wrong_address_and_missing_listener():
    with socket.socket() as sock:
        sock.bind(("0.0.0.0", 0))
        port = sock.getsockname()[1]
        sock.listen()
        with pytest.raises(RuntimeError, match="unexpected listener"):
            guard.reader_busy(os.getpid(), port)
    with pytest.raises(RuntimeError, match="absent"):
        guard.reader_busy(os.getpid(), port)


def archive(rev, extra=None):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as tar:
        for name, value in [(str(guard.ROUTER / "router.py"), rev), (str(guard.UNIT), "unit")]:
            member = tarfile.TarInfo(name)
            member.size = len(value)
            tar.addfile(member, io.BytesIO(value.encode()))
        if extra:
            tar.addfile(extra)
    return data.getvalue()


def test_archive_revision_and_atomic_exchange(tmp_path):
    old = tmp_path / "src"
    stage = tmp_path / "candidate"
    for path, rev in ((old, "prior"), (stage, "new")):
        digest = guard.unpack(archive(rev), path)
        (path / ".archive-rev").write_text(rev)
        guard.verify_tree(path, rev, digest)
    guard.exchange(old, stage)
    guard.verify_tree(old, "new", guard.unpack(archive("new")))
    guard.verify_tree(stage, "prior", guard.unpack(archive("prior")))
    guard.exchange(old, stage)
    with pytest.raises(RuntimeError, match="changed"):
        guard.verify_tree(old, "new", guard.unpack(archive("new")))
    (old / guard.ROUTER / "router.py").write_text("locally edited")
    with pytest.raises(RuntimeError, match="changed"):
        guard.verify_tree(old, "prior", guard.unpack(archive("prior")))


def test_unexpected_archive_contents_cannot_leave_staging(tmp_path):
    for i, name in enumerate(("/absolute", "node-py/../../next", "node-py/other")):
        entry = tarfile.TarInfo(name)
        if i == 2:
            entry.type = tarfile.SYMTYPE
            entry.linkname = str(tmp_path.parent)
        with pytest.raises(RuntimeError):
            guard.unpack(archive("version", entry), tmp_path / str(i))
    assert not (tmp_path / "next").exists()


@pytest.mark.parametrize("args", [
    ("--check-only",),
    ("--guard-from", "a" * 40, "--rev", "b" * 40),
    ("requester", "--guard-from", "a" * 40, "--rev", "b" * 40),
    ("worker", "--guard-from", "a" * 40, "--rev", "b" * 40),
    ("requester", "worker", "--guard-from", "a" * 40, "--rev", "b" * 40),
])
def test_guard_has_no_unguarded_implicit_target(tmp_path, args):
    config = tmp_path / "hosts"
    config.write_text('HOSTS=("requester|local|na|http://localhost|0" '
                      '"worker|local|na|http://localhost|1|archive")\n')
    result = subprocess.run(["bash", str(ROOT / "scripts/harmony-router-rollout.sh"), *args],
                            env={"HOME": str(tmp_path), "HARMONY_ROUTER_HOSTS_FILE": str(config),
                                 "PATH": os.environ["PATH"]}, timeout=5, capture_output=True)
    assert result.returncode == 2 and b"FAILED:" in result.stderr
    assert not (tmp_path / ".local").exists()


def test_managed_installation_preflight_and_noop(tmp_path, monkeypatch):
    # The serving process and loopback listener are real. Only the service
    # manager's PID lookup is injected to keep the test off the user bus.
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    state = {"status": "ok", "role": "router", "units": {}, "revision": "older",
             "router_id": "router-test", "contract": 1, "region": None, "fleet_url": "http://fleet"}

    class LocalHealth(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/health"
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(state).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), LocalHealth)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(guard, "PORT", server.server_port)
        monkeypatch.setattr(guard, "active_pid", os.getpid)
        monkeypatch.setenv("PATH", str(tmp_path))  # cannot reach the real service manager
        base = tmp_path / ".local/share/harmony-router"
        src = base / "src"
        unit = tmp_path / ".config/systemd/user" / guard.SERVICE
        env = tmp_path / ".config/harmony-router/env"
        engine = base / "venv/bin/python"
        for path in (unit, env, engine):
            path.parent.mkdir(parents=True, exist_ok=True)
        engine.symlink_to(sys.executable)
        unit.write_text("unit")
        env.write_text(guard.settings("test", "http://fleet", "", "older"))
        old = guard.unpack(archive("prior"), src)
        (src / ".archive-rev").write_text("older")
        monkeypatch.chdir(src / guard.ROUTER)
        data = archive("class fr:\n    ROUTE_CONTRACT = 1\n")
        args = ("test", "http://fleet", "", "older", "next", old, guard.unpack(data), data)
        guard.apply(*args, check=True)
        guard.apply("test", "http://fleet", "", "older", "older", old, old, b"")
        state["units"] = {"llm": {}}
        with pytest.raises(RuntimeError, match="requester"):
            guard.apply(*args)
        state["units"] = {}
        env.write_text("unmanaged")
        with pytest.raises(RuntimeError, match="settings"):
            guard.apply(*args)
        assert env.read_text() == "unmanaged"
        assert not list(base.glob("stage-*"))
        guard.verify_tree(src, "older", old)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
