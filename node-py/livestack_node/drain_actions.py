"""What a drain does once its scope is idle (openspec yakgrid-drain-restart, task 2.3/2.4).

A drain with an ``action`` is carried out by the host broker itself: the requester asks for
"restart this node at idle" and gets ``done`` or ``failed`` back, without touching systemd.

* ``restart``: restart the node's service, then verify (its ``/health`` answers and its
  capability is ready within ``ready_timeout_s``).
* ``stop``: stop the node's service; verified when it no longer answers.
* ``switch-release``: write ``release.content`` as the drop-in ``release.name`` for the node's
  service, reload systemd, restart, verify; when verification fails the drop-in is put back
  as it was (or removed, if it was new) and the service restarted on what it ran before
  (``rolled_back``).

The service is the one the node reported it runs as (``service`` in its residence report,
read from its own cgroup). The broker acts on nothing else, so an action can only reach a
process that registered with it.

A broker drain's action restarts the broker itself. Before it does, the reservation ledger's
reservations and releasing evictions are written into the drain record (``handoff``), and the
broker that starts reloads them before its first plan (`load_handoff`).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from typing import Callable, List, Optional

ACTIONS = ("restart", "stop", "switch-release")
_UNIT = re.compile(r"^[A-Za-z0-9@_.:-]+\.service$")
_LAUNCHD = re.compile(r"^launchd:[A-Za-z0-9_.-]+$")
_USER_UNIT = re.compile(r"^user:([a-z_][a-z0-9_-]*):([A-Za-z0-9@_.:-]+\.service)$")
_DROPIN = re.compile(r"^[A-Za-z0-9_.-]+\.conf$")


def systemctl(args: List[str]) -> subprocess.CompletedProcess:
    return subprocess.run(["sudo", "-n", "systemctl", *args], capture_output=True, text=True, timeout=120)


def ordered(done) -> bool:
    """Whether systemd took the order to restart this very process. It stops the whole service at
    once, and its SIGTERM can end the `systemctl` that gave the order before that one returns."""
    return done.returncode in (0, -15, 143)


def _dropin_dir(unit: str) -> str:
    u = user_unit(unit)
    if u:
        import pwd
        return os.path.join(pwd.getpwnam(u[0]).pw_dir, ".config/systemd/user", f"{u[1]}.d")
    return f"/etc/systemd/system/{unit}.d"


def read_dropin(unit: str, name: str) -> Optional[str]:
    """The drop-in's current content, or None when there is none."""
    try:
        with open(os.path.join(_dropin_dir(unit), name)) as fh:
            return fh.read()
    except OSError:
        return None


def write_dropin(unit: str, name: str, content: Optional[str]) -> None:
    """Write (or, with ``content`` None, remove) a drop-in for ``unit`` as root."""
    path = os.path.join(_dropin_dir(unit), name)
    if content is None:
        subprocess.run(["sudo", "-n", "rm", "-f", path], check=True, timeout=30)
        return
    subprocess.run(["sudo", "-n", "mkdir", "-p", os.path.dirname(path)], check=True, timeout=30)
    subprocess.run(["sudo", "-n", "tee", path], input=content, text=True, check=True,
                   stdout=subprocess.DEVNULL, timeout=30)


def probe(node_url: str, timeout: float = 5.0) -> Optional[dict]:
    """The node's capability when it answers and says it is ready, else None."""
    base = node_url.rstrip("/")
    root = base[: -len("/livestack")] if base.endswith("/livestack") else base
    try:
        try:
            with urllib.request.urlopen(root + "/health", timeout=timeout):
                pass
        except urllib.error.HTTPError as e:
            # A facade whose card another job has leased whole says so with 503. It is up.
            if e.code != 503 or json.loads(e.read()).get("status") != "device_busy":
                raise
        with urllib.request.urlopen(base + "/capability", timeout=timeout) as r:
            cap = json.loads(r.read())
        # `ready: false` with "no unit resident" is a node that is up and idle (a facade's
        # `ready` means warm), not one that failed: a cold-started yakgrid-llm never warms on
        # its own, and xc-tower-ubuntu's switch-release was rolled back for it (2026-12-04).
        idle = cap.get("detail") == "no unit resident"
        return cap if cap.get("ready", True) or idle or cap.get("device_busy") else None
    except Exception:
        return None


class Runner:
    """Carries out one action; every side effect goes through the injectable functions,
    so tests drive it with a fake systemd."""

    def __init__(self, systemctl: Optional[Callable] = None, write_dropin: Optional[Callable] = None,
                 probe: Optional[Callable] = None, sleep: Callable = time.sleep,
                 clock: Callable = time.monotonic, read_dropin: Optional[Callable] = None,
                 request: Optional[Callable] = None):
        self._fns = {"systemctl": systemctl, "write_dropin": write_dropin, "probe": probe,
                     "read_dropin": read_dropin, "request": request}
        self.sleep, self.clock = sleep, clock

    def __getattr__(self, name):
        # Unset functions resolve to this module's at call time (tests patch the module).
        fns = self.__dict__.get("_fns") or {}
        if name in fns:
            return fns[name] or globals()[name]
        raise AttributeError(name)

    def _verify(self, node_url: str, ready_timeout_s: float, want_up: bool = True) -> bool:
        end = self.clock() + ready_timeout_s
        while True:
            up = self.probe(node_url) is not None
            if up == want_up:
                return True
            if self.clock() >= end:
                return False
            self.sleep(2.0)

    def run(self, rec: dict, update: Callable[..., dict]) -> dict:
        action, unit, node_url = rec["action"], rec["service"], rec.get("target")
        timeout = float(rec.get("ready_timeout_s") or 240)
        rec = update(state="acting")
        if action == "stop":
            done = self.systemctl([*manager_args(unit), "stop", unit_name(unit)])
            if done.returncode != 0:
                return update(state="failed", why=f"systemctl stop: {done.stderr.strip()[-300:]}")
            rec = update(state="verifying")
            ok = self._verify(node_url, timeout, want_up=False) if node_url else True
            return update(state="done" if ok else "failed", why=None if ok else "still answers")
        if action == "switch-release":
            rel = rec["release"]
            try:
                # What the drop-in said before, so a rollback puts it back rather than
                # deleting a release the service ran on.
                previous = self.read_dropin(unit, rel["name"])
                self.write_dropin(unit, rel["name"], rel["content"])
                if self.systemctl([*manager_args(unit), "daemon-reload"]).returncode != 0:
                    raise RuntimeError("daemon-reload failed")
            except Exception as e:
                return update(state="failed", why=f"writing the drop-in: {e}")
        done = (launchctl_restart(unit.split(":", 1)[1]) if unit.startswith("launchd:")
                else self.systemctl([*manager_args(unit), "restart", unit_name(unit)]))
        rec = update(state="verifying")
        ok = done.returncode == 0 and (self._verify(node_url, timeout) if node_url else True)
        why = (f"systemctl restart: {done.stderr.strip()[-300:]}" if done.returncode
               else f"not ready within {timeout:g}s")
        if ok and action == "switch-release" and node_url:
            # Readiness is not service. A release on another code line answered every
            # readiness check and refused every real take (xc-tower drama3 2026-12-04, 400
            # 'unknown speech engine'): each unit's real-request probe must pass before done.
            failed = run_probes(node_url, rec["release"].get("probes") or [], self.request, self.sleep,
                                self.clock)
            if failed:
                ok, why = False, f"real-request probe failed: {failed}"
        if ok:
            return update(state="done")
        if action == "switch-release":
            try:
                self.write_dropin(unit, rec["release"]["name"], previous)
                self.systemctl([*manager_args(unit), "daemon-reload"])
                self.systemctl([*manager_args(unit), "restart", unit_name(unit)])
                back = self._verify(node_url, timeout) if node_url else True
                return update(state="rolled_back", why=why,
                              rollback="verified" if back else "not ready after rollback")
            except Exception as e:
                return update(state="failed", why=f"{why}; rollback failed: {e}")
        return update(state="failed", why=why)


def release_spec(rel) -> "tuple[Optional[dict], str]":
    """(the switch-release spec to record, or None; why not). A switch onto another code line
    must prove a real request per unit (`probes`), not readiness alone (xc-tower drama3
    2026-12-04: ready, and a 400 on every take). Only a caller stating the release is the same
    code line (`same_line: true`) may skip them."""
    rel = rel if isinstance(rel, dict) else {}
    if not valid_dropin(rel.get("name")) or not isinstance(rel.get("content"), str):
        return None, "switch-release needs release {name: <x>.conf, content}"
    probes = rel.get("probes")
    if probes is not None and (not isinstance(probes, list) or not all(
            isinstance(p, dict) and isinstance(p.get("path"), str) and p["path"].startswith("/")
            for p in probes)):
        return None, "release.probes must be a list of {method, path, ...}"
    if not probes and rel.get("same_line") is not True:
        return None, ("switch-release needs release.probes (a real request per unit), "
                      "or release.same_line: true")
    return {"name": rel["name"], "content": rel["content"], "probes": probes or [],
            "same_line": rel.get("same_line") is True}, ""


def request(url: str, method: str, body=None, headers=None, timeout: float = 600.0):
    """(status, parsed JSON or None, raw text) of one HTTP call; never raises for an HTTP status."""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method, headers={
        **({"Content-Type": "application/json"} if body is not None else {}), **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            status = r.status
    except urllib.error.HTTPError as e:
        raw, status = e.read().decode("utf-8", "replace"), e.code
    try:
        return status, json.loads(raw), raw
    except ValueError:
        return status, None, raw


def run_probes(node_url: str, probes: list, request=None, sleep=time.sleep,
               clock=time.monotonic) -> Optional[str]:
    """Run a release's real-request probes against the node (its root, not /livestack), in
    order; None when all pass, else what failed. A probe: {method, path, body?, headers?,
    expect: [status...] (default 200..299)}; with `until: {field, in: [...], fail_in: [...]}`
    it is repeated (every 5 s, within `within_s`, default 900) until the field reaches a value,
    for an asynchronous job (submit, then poll its status)."""
    request = request or globals()["request"]
    base = node_url.rstrip("/")
    root = base[: -len("/livestack")] if base.endswith("/livestack") else base
    for p in probes:
        expect = set(p.get("expect") or range(200, 300))
        end = clock() + float(p.get("within_s", 900))
        until = p.get("until")
        while True:
            try:
                status, value, raw = request(root + p["path"], p.get("method", "GET"), p.get("body"),
                                             p.get("headers"), float(p.get("timeout_s", 600)))
            except Exception as e:
                return f"{p.get('method', 'GET')} {p['path']}: {type(e).__name__}: {e}"[:300]
            if status not in expect:
                return f"{p.get('method', 'GET')} {p['path']} answered {status}: {raw[:200]}"
            if not until:
                break
            got = (value or {}).get(until["field"]) if isinstance(value, dict) else None
            if got in (until.get("in") or []):
                break
            if got in (until.get("fail_in") or []) or clock() >= end:
                return f"{p['path']}: {until['field']}={got!r}"
            sleep(5.0)
    return None


def ledger_handoff(ledger) -> dict:
    """The reservation ledger's in-flight state, for the broker that starts next."""
    with ledger._lock:
        return {"reserved": [[k, d, dict(v)] for (k, d), v in ledger.reserved.items()],
                "releasing": [[k, d, dict(v["bytes"])] for (k, d), v in ledger.releasing.items()]}


def load_handoff(ledger, handoff: dict, now: float) -> int:
    """Reload a handoff before the first plan; returns how many entries it restored."""
    n = 0
    for kind, device, res in (handoff or {}).get("reserved") or []:
        ledger.reserve(kind, device, res)
        n += 1
    for kind, device, res in (handoff or {}).get("releasing") or []:
        with ledger._lock:
            ledger.releasing[(kind, device)] = {"bytes": dict(res), "at": now}
        n += 1
    return n


def node_busy(node_url: str, timeout: float = 5.0) -> List[str]:
    """What a node is still doing, from its own counters: requests in flight through it and
    units busy. A drain is not over while an admitted request still runs there (a painting
    admitted minutes ago holds no admission at the broker). A node that refuses the
    connection is doing nothing; one that does not answer in time counts as busy."""
    base = node_url.rstrip("/")
    try:
        with urllib.request.urlopen(base + "/capability", timeout=timeout) as r:
            cap = json.loads(r.read())
        with urllib.request.urlopen(base + "/residence", timeout=timeout) as r:
            res = json.loads(r.read())
    except urllib.error.URLError as e:
        if isinstance(getattr(e, "reason", None), ConnectionRefusedError):
            return []
        return [f"unreadable: {e}"]
    except Exception as e:
        return [f"unreadable: {e}"]
    busy = []
    load = cap.get("load") or {}
    if "requests_open" in load:
        pending = load["requests_open"]
        if type(pending) is not int or pending < 0:
            return ["unreadable: invalid open request count"]
        if pending:
            busy.append(f"{pending} open request(s)")
    n = int(load.get("in_flight") or 0)
    if n:
        busy.append(f"{n} request(s) in flight")
    for u in res.get("units") or []:
        q = u.get("queue") if isinstance(u.get("queue"), dict) else {}
        if u.get("busy") or int(q.get("in_flight") or 0) or int(q.get("waiting") or 0) or u.get("loading"):
            busy.append(f"{u.get('kind')} busy")
    return busy


def own_service() -> Optional[str]:
    """The systemd service this process runs as, or None."""
    try:
        with open("/proc/self/cgroup") as fh:
            last = fh.read().strip().splitlines()[-1].split("/")[-1]
        return last if valid_unit(last) else None
    except OSError:
        return None


def valid_unit(name: str) -> bool:
    """A systemd service (`x.service`) or a launchd job (`launchd:<label>`)."""
    return bool(_UNIT.match(name or "") or _LAUNCHD.match(name or "") or _USER_UNIT.match(name or ""))


def user_unit(service: str):
    """(user, unit) for a unit under a user's systemd manager (`user:<user>:<unit>`), or None."""
    m = _USER_UNIT.match(service or "")
    return (m.group(1), m.group(2)) if m else None


def manager_args(service: str) -> list:
    """systemctl arguments that reach the manager running ``service``."""
    u = user_unit(service)
    return ["--user", f"--machine={u[0]}@"] if u else []


def unit_name(service: str) -> str:
    u = user_unit(service)
    return u[1] if u else service


def unsupported(service: str, action: str) -> Optional[str]:
    """Why ``action`` cannot be carried out on ``service``, or None."""
    if service.startswith("launchd:") and action != "restart":
        return (f"{service} is a launchd job: only restart is carried out (launchctl kickstart); "
                f"a launchd release switch edits its plist, which this broker does not do")
    return None


def launchctl_restart(label: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{label}"],
                          capture_output=True, text=True, timeout=120)


def service_listening_on(port: int) -> Optional[str]:
    """The systemd service of the process listening on ``port`` here (Linux), or None. For a
    node that predates reporting its own service: its listener's cgroup names it."""
    try:
        inodes = set()
        for table in ("/proc/net/tcp", "/proc/net/tcp6"):
            with open(table) as fh:
                for line in list(fh)[1:]:
                    f = line.split()
                    if f[3] == "0A" and int(f[1].rsplit(":", 1)[1], 16) == port:
                        inodes.add(f[9])
        if not inodes:
            return None
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                for fd in os.listdir(f"/proc/{pid}/fd"):
                    link = os.readlink(f"/proc/{pid}/fd/{fd}")
                    if link.startswith("socket:[") and link[8:-1] in inodes:
                        with open(f"/proc/{pid}/cgroup") as fh:
                            path = fh.read().strip().splitlines()[-1].split(":", 2)[-1]
                        last = path.split("/")[-1]
                        if not _UNIT.match(last):
                            return None
                        if "/user@" in path:
                            import pwd
                            return f"user:{pwd.getpwuid(os.stat(f'/proc/{pid}').st_uid).pw_name}:{last}"
                        return last
            except OSError:
                continue
    except (OSError, ValueError, IndexError):
        return None
    return None


def valid_dropin(name: str) -> bool:
    return bool(_DROPIN.match(name or ""))
