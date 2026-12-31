"""Run an actual archive requester through a controlled pause between images."""
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest

from test_guard_router_archive import ROOT, guard

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux requester guard")
OLD, NEXT = "1" * 40, "2" * 40
PAUSE = """
if __name__ == "__main__":
    import time
    from pathlib import Path
    root = Path.home()
    (root / "enter").touch()
    end = time.monotonic() + 10
    while not (root / "ready").exists():
        if time.monotonic() > end:
            raise RuntimeError("test client never arrived")
        time.sleep(0.01)
"""


def _archive(pause=False):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name in ("livestack_node", "examples/yakgrid-llm"):
            for path in sorted((ROOT / "node-py" / name).rglob("*")):
                if not path.is_file() or path.is_symlink() or "__pycache__" in path.parts:
                    continue
                if path.suffix not in (".py", ".json", ".service") and "data" not in path.parts:
                    continue
                value = path.read_bytes()
                if pause and path == ROOT / guard.ROUTER / "router.py":
                    anchor = b"from __future__ import annotations\n"
                    assert value.count(anchor) == 1
                    value = value.replace(anchor, anchor + PAUSE.encode())
                member = tarfile.TarInfo(str(path.relative_to(ROOT)))
                member.size = len(value)
                tar.addfile(member, io.BytesIO(value))
    return out.getvalue()


@pytest.fixture
def managed(tmp_path, monkeypatch):
    received = []

    class Fleet(BaseHTTPRequestHandler):
        def respond(self, data):
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            assert self.path == "/fleet"
            node = {"peer": fleet + "/livestack", "state": "fresh", "ready": True, "kinds": ["llm"],
                    "units": [{"kind": "u", "resident": True, "attributes": {"class": "llm"}}]}
            self.respond({"generated_at": time.time(), "hosts": {"a": {"nodes": [node]}}})

        def do_POST(self):
            self.rfile.read(int(self.headers["content-length"]))
            received.append(self.headers.get("x-request-id"))
            self.respond({"choices": []})

    backend = ThreadingHTTPServer(("127.0.0.1", 0), Fleet)
    fleet = "http://127.0.0.1:%s" % backend.server_port
    thread = threading.Thread(target=backend.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("YAKGRID_ROUTER_VIEW_REFRESH_S", "0")
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        monkeypatch.setattr(guard, "PORT", free.getsockname()[1])
    base = tmp_path / ".local/share/yakgrid-router"
    src = base / "src"
    env = tmp_path / ".config/yakgrid-router/env"
    unit = tmp_path / ".config/systemd/user" / guard.SERVICE
    exe = base / "venv/bin/python"
    for path in (exe.parent.parent, unit, env):
        path.parent.mkdir(parents=True, exist_ok=True)
    (base / "venv").symlink_to(sys.prefix, target_is_directory=True)
    previous = guard.unpack(_archive(), src)
    (src / ".archive-rev").write_text(OLD + "\n")
    unit.write_bytes((src / guard.UNIT).read_bytes())
    env.write_text(guard.settings("test", fleet, "", OLD))
    address = f"http://127.0.0.1:{guard.PORT}"
    child_env = dict(HOME=str(tmp_path), PATH=os.defpath, PYTHONPATH=str(src / "node-py"),
                     YAKGRID_ROUTER_VIEW_REFRESH_S="0")
    child_env.update(line.split("=", 1) for line in env.read_text().splitlines())
    child = subprocess.Popen([str(exe), "-B", "router.py"], cwd=src / guard.ROUTER, env=child_env)
    monkeypatch.setattr(guard, "active_pid", lambda: child.pid if child.poll() is None else -1)
    try:
        deadline = time.monotonic() + 12
        while True:
            try:
                with urllib.request.urlopen(address + "/health", timeout=1) as r:
                    state = json.load(r)
                break
            except OSError:
                if time.monotonic() >= deadline or child.poll() is not None:
                    raise
                time.sleep(0.02)
        assert state["revision"] == OLD
        data = _archive(pause=True)
        args = ("test", fleet, "", OLD, NEXT, previous, guard.unpack(data), data)
        yield child, state, address, args, received
    finally:
        (tmp_path / "ready").touch()
        if child.poll() is None:
            child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
            raise
        backend.shutdown()
        backend.server_close()
        thread.join(timeout=2)


def test_real_request_queues_while_new_image_is_starting(managed, tmp_path):
    child, state, address, args, received = managed
    assert state.get("listener_handoff") == "exec-v1"
    original_run = subprocess.run

    def isolated_run(argv, **kw):
        assert "systemctl" not in argv
        return original_run(argv, **kw)

    # The service manager cannot run in an isolated test. Launch the same
    # command and verify its real process, socket, /health and HTTP dispatch.
    with patch.object(guard.subprocess, "run", isolated_run), ThreadPoolExecutor(1) as pool:
        job = pool.submit(guard.apply, *args)
        try:
            end = time.monotonic() + 14
            while not (tmp_path / "enter").exists():
                if job.done():
                    job.result()
                    pytest.fail("candidate did not start")
                assert time.monotonic() < end
                time.sleep(0.01)
            with socket.create_connection(("127.0.0.1", guard.PORT), timeout=4) as sock:
                body = json.dumps({"state": {"message": "Ready."}, "model": "require:class=llm",
                                   "questions": {"q": {"type": "choice", "criteria": {"a": "yes", "b": "no"}}}})
                sock.sendall(("POST /v1/classifier HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
                              "X-Request-ID: crossing-1\r\nContent-Type: application/json\r\n"
                              f"Content-Length: {len(body)}\r\n\r\n{body}").encode())
                assert received == []
                assert guard.reader_busy(child.pid)
                (tmp_path / "ready").touch()
                sock.settimeout(10)
                from http.client import HTTPResponse
                response = HTTPResponse(sock)
                response.begin()
                result = response.read()
                assert response.status == 200, result
        finally:
            (tmp_path / "ready").touch()
        job.result(timeout=10)
        assert received == ["crossing-1"]
        assert child.poll() is None
        with urllib.request.urlopen(address + "/health", timeout=3) as r:
            assert json.load(r)["revision"] == NEXT
        guard.apply("test", args[1], "", NEXT, NEXT, args[6], args[6], b"")
        assert received == ["crossing-1"]


def test_no_exchange_ignores_signal_and_an_ordinary_stop_releases_the_port(managed):
    child, _, address, _, received = managed
    with socket.create_connection(("127.0.0.1", guard.PORT), timeout=3) as reader:
        os.kill(child.pid, guard.signal.SIGUSR2)
        reader.sendall(b"GET /health HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        assert b"200 OK" in reader.recv(1024)
    with urllib.request.urlopen(address + "/health", timeout=3) as r:
        assert json.load(r)["revision"] == OLD
    assert child.poll() is None and not received
    # Negative control. A service stop before starting another listener
    # closes the queue. No synthetic traffic may leave the local machine.
    child.terminate()
    child.wait(timeout=5)
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", guard.PORT), timeout=1)


def test_signal_failure_retains_one_pair_and_never_issues_restart(managed, tmp_path, monkeypatch):
    child, _, address, args, _ = managed
    base = tmp_path / ".local/share/yakgrid-router"
    original_run = subprocess.run
    signals = []

    def stop_signal(fd, signum):
        signals.append(signum)
        raise PermissionError("test denied handoff")

    def safe_run(argv, **kwargs):
        assert "systemctl" not in argv
        return original_run(argv, **kwargs)

    # There is no safe way to revoke permission mid-signal on a real service.
    monkeypatch.setattr(guard.signal, "pidfd_send_signal", stop_signal)
    monkeypatch.setattr(guard.subprocess, "run", safe_run)
    with pytest.raises(PermissionError, match="denied handoff"):
        guard.apply(*args)
    guard.verify_tree(base / "activation-recovery/src", OLD, args[5])
    assert (base / "activation-recovery/env").read_text() == guard.settings("test", args[1], "", OLD)
    assert not list(base.glob("stage-*"))
    with pytest.raises(RuntimeError, match="prior recovery pending"):
        guard.apply(*args)
    assert signals == [guard.signal.SIGUSR2]
    assert child.poll() is None
    with urllib.request.urlopen(address + "/health", timeout=3) as r:
        assert json.load(r)["revision"] == OLD


def test_preflight_rejects_incompatible_candidate_without_switching(managed):
    child, _, address, args, _ = managed
    # Keep the real unit unchanged while stripping the handoff module.
    with io.BytesIO() as buf:
        with tarfile.open(fileobj=io.BytesIO(args[-1]), mode="r:") as original:
            with tarfile.open(fileobj=buf, mode="w") as out:
                for member in original:
                    if member.name != str(guard.HANDOFF):
                        out.addfile(member, original.extractfile(member))
        incompatible = buf.getvalue()
    with pytest.raises(RuntimeError, match="cannot preserve"):
        guard.apply(*args[:6], guard.unpack(incompatible), incompatible, check=True)
    assert child.poll() is None
    with urllib.request.urlopen(address + "/health", timeout=3) as r:
        assert json.load(r)["revision"] == OLD


def test_descriptor_must_already_listen_on_the_same_loopback_port(monkeypatch):
    # These malformed descriptors must never be tried against a live service.
    monkeypatch.syspath_prepend(str(ROOT / guard.ROUTER))
    import requester_listener as mod
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        with pytest.raises(ValueError, match="unexpected"):
            mod._inherited(str(os.dup(listener.fileno())), port)
        listener.listen()
        with pytest.raises(ValueError, match="unexpected"):
            mod._inherited(str(os.dup(listener.fileno())), 1)
        fd = os.dup(listener.fileno())
        os.set_inheritable(fd, True)
        with mod._inherited(str(fd), port) as inherited:
            assert not inherited.get_inheritable()
        with pytest.raises(ValueError, match="invalid"):
            mod._inherited("1", port)
        monkeypatch.setenv(mod.FD_ENV, str(listener.fileno()))
        with pytest.raises(RuntimeError, match="outside"):
            mod.managed(["127.0.0.1", "::1"], False, OLD)
