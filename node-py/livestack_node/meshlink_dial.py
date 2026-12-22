"""`meshlink://` HTTP targets: an HTTP connection whose socket is a meshlink stream.

`meshlink://<svc>@<label>/path` reaches service `<svc>` exposed by host `<label>`;
`meshlink://<svc>/path` lets the roster name the host (exactly one must expose it).
This is meshlink's own `<svc>@<label>` naming.

Nothing of meshlink is embedded here. The host's `meshlinkd` already holds the
identity, tokens and route policy (`mesh-route-core`: direct endpoint, else a
permitted relay door), and offers them on an owner-only Unix socket
(`$MESHLINK_HOME/meshlinkd.sock`, default `~/.config/meshlink`). Its wire is one
JSON line per connection:

* `{"op":"roster"}` -> one JSON line, the account roster or `{"error": ...}`;
* `{"op":"connect","target":<label>,"svc":<svc>}` -> `ok\\n` then the raw duplex
  stream, or `err <reason>\\n` and close.

HTTP/1.1 then runs over the stream unchanged, so every caller of the dial seam
(transport.py) keeps urllib's error surface: a dial failure is an `OSError`
(`URLError` through urllib), named by `MeshlinkDialError.degradation`.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import socket
import threading
import time
import urllib.request
from typing import Callable, Dict, Mapping, Optional, Tuple

#: Overrides the socket path (tests, a non-default MESHLINK_HOME for a service account).
SOCKET_ENV = "LIVESTACK_MESHLINK_SOCKET"
ANSWER_LIMIT = 4096          # meshlinkd's own bound on one API line
ROSTER_LIMIT = 1024 * 1024
ROSTER_TTL = 60.0
_NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,62}")


class MeshlinkDialError(OSError):
    """`meshlinkd` is absent, or could not give the stream. An OSError, so urllib and
    the transfer loop treat it as the connection failure it is; `degradation` names it:
    `meshlink_unavailable`, `meshlink_refused`, `meshlink_no_service`,
    `meshlink_ambiguous` or `meshlink_protocol`."""

    def __init__(self, degradation: str, message: str):
        super().__init__(f"{degradation}: {message}")
        self.degradation = degradation


def socket_path(env: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if env is None else env
    if env.get(SOCKET_ENV):
        return env[SOCKET_ENV]
    home = env.get("MESHLINK_HOME") or os.path.join(os.path.expanduser("~"), ".config", "meshlink")
    return os.path.join(home, "meshlinkd.sock")


def parse(netloc: str) -> Tuple[str, Optional[str]]:
    """`'svc@label'` -> `('svc', 'label')`; `'svc'` -> `('svc', None)`."""
    svc, _, label = netloc.partition("@") if "@" in netloc else (netloc, "", "")
    for part in (svc, label) if label else (svc,):
        if not _NAME.fullmatch(part):
            raise ValueError(f"meshlink target {netloc!r} must be <svc>@<label> or <svc> "
                             "(lowercase names, no port)")
    return svc, label or None


def _request(op: Dict[str, str], timeout: float, path: Optional[str]) -> socket.socket:
    family = getattr(socket, "AF_UNIX", None)
    path = path or socket_path()
    if family is None:
        raise MeshlinkDialError("meshlink_unavailable",
                                "this platform has no Unix sockets to reach meshlinkd")
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(path)
        sock.sendall(json.dumps(op).encode() + b"\n")
    except OSError as error:
        sock.close()
        raise MeshlinkDialError("meshlink_unavailable", f"meshlinkd socket {path}: {error}") from error
    return sock


def _read_line(sock: socket.socket, limit: int, bytewise: bool) -> str:
    """One `\\n`-terminated line. `bytewise` for `connect`: what follows the line is
    the stream's first bytes and must stay in the socket for http.client."""
    line = bytearray()
    while not line.endswith(b"\n"):
        if len(line) > limit:
            raise MeshlinkDialError("meshlink_protocol", f"meshlinkd answer exceeds {limit} bytes")
        try:
            chunk = sock.recv(1 if bytewise else 65536)
        except OSError as error:
            raise MeshlinkDialError("meshlink_unavailable", f"meshlinkd did not answer: {error}") from error
        if not chunk:
            raise MeshlinkDialError("meshlink_unavailable", "meshlinkd closed before answering")
        line += chunk
    return line[:-1].decode("utf-8", "replace")


def roster(timeout: float = 10.0, path: Optional[str] = None) -> dict:
    sock = _request({"op": "roster"}, timeout, path)
    with sock:
        line = _read_line(sock, ROSTER_LIMIT, bytewise=False)
    try:
        data = json.loads(line)
    except ValueError as error:
        raise MeshlinkDialError("meshlink_protocol", f"roster is not JSON: {error}") from error
    if not isinstance(data, dict) or "error" in data or not isinstance(data.get("hosts"), list):
        raise MeshlinkDialError("meshlink_unavailable", f"roster refused: {data.get('error') if isinstance(data, dict) else data!r}")
    return data


class Resolver:
    """Which host exposes `svc`, from the roster, cached `ttl` seconds per service."""

    def __init__(self, read_roster: Callable[[float], dict] = roster, ttl: float = ROSTER_TTL,
                 clock: Callable[[], float] = time.monotonic):
        self._read, self._ttl, self._clock = read_roster, ttl, clock
        self._lock = threading.Lock()
        self._cache: Dict[str, Tuple[float, str]] = {}

    def label(self, svc: str, timeout: float) -> str:
        now = self._clock()
        with self._lock:
            hit = self._cache.get(svc)
            if hit and now - hit[0] < self._ttl:
                return hit[1]
        hosts = sorted({str(h.get("label")) for h in self._read(timeout)["hosts"]
                        if isinstance(h, dict) and any(
                            isinstance(s, dict) and s.get("svc") == svc for s in h.get("services") or ())})
        if not hosts:
            raise MeshlinkDialError("meshlink_no_service", f"no roster host exposes {svc!r}")
        if len(hosts) > 1:
            raise MeshlinkDialError("meshlink_ambiguous", f"{svc!r} is exposed by {', '.join(hosts)}; "
                                    f"pin one with meshlink://{svc}@<label>")
        with self._lock:
            self._cache[svc] = (now, hosts[0])
        return hosts[0]

    def forget(self, svc: str) -> None:
        with self._lock:
            self._cache.pop(svc, None)


RESOLVER = Resolver()


def open_stream(svc: str, label: Optional[str], timeout: float, *,
                resolver: Optional[Resolver] = None, path: Optional[str] = None) -> socket.socket:
    """A connected socket carrying the stream to `svc` on `label` (resolved when None)."""
    resolver = resolver or RESOLVER
    target = label or resolver.label(svc, timeout)
    sock = _request({"op": "connect", "target": target, "svc": svc}, timeout, path)
    try:
        answer = _read_line(sock, ANSWER_LIMIT, bytewise=True)
    except BaseException:
        sock.close()
        raise
    if answer == "ok":
        return sock
    sock.close()
    if label is None:
        resolver.forget(svc)  # the service may have moved: resolve again on the next dial
    reason = answer[4:] if answer.startswith("err ") else answer
    raise MeshlinkDialError("meshlink_refused", f"{svc}@{target}: {reason}")


class MeshlinkConnection(http.client.HTTPConnection):
    """`http.client.HTTPConnection` for a `meshlink://` netloc (`svc@label` or `svc`)."""

    def __init__(self, netloc: str, timeout=30.0, **_ignored):
        self.svc, self.label = parse(netloc)
        # The Host header names the host (or the service): never the `svc@label` form.
        super().__init__(self.label or self.svc, 80, timeout=timeout)

    def connect(self) -> None:
        timeout = self.timeout if isinstance(self.timeout, (int, float)) else 30.0
        self.sock = open_stream(self.svc, self.label, timeout)


class MeshlinkHandler(urllib.request.AbstractHTTPHandler):
    """urllib handler for `meshlink://` URLs: same redirect and error processing as http."""

    def meshlink_open(self, req):
        return self.do_open(MeshlinkConnection, req)

    def meshlink_request(self, req):
        if not req.has_header("Host"):
            svc, label = parse(req.host)
            req.add_unredirected_header("Host", label or svc)
        return self.do_request_(req)


_opener = None
_opener_lock = threading.Lock()


def opener() -> urllib.request.OpenerDirector:
    global _opener
    with _opener_lock:
        if _opener is None:
            _opener = urllib.request.build_opener(MeshlinkHandler)
        return _opener
