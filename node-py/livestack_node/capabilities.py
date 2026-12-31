"""What a card has been seen to do, not what a path suggests it could.

    python -m livestack_node.capabilities --of /usr/bin/chromium browser-webgl -- <proof command>

A host counted as having a browser because /usr/bin/chromium existed. On 2026-12-29 that chose
zz-joe, whose two cards the browser check could not handle, and every check sent there failed.
A capability is now proved by running it: `gpu_run --capability NAME --proof CMD` runs CMD on
the leased card before the job wherever the card has no result yet. The result is kept per
card and is void once the driver or a program it depends on changes, so an update is proved
again by the next job. A failure is tried again after an hour: it may have been the moment.
"""
import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

RETRY_FAILED_S = 3600.0
PROOF_S = 90.0


def _file() -> Path:
    return Path(os.environ.get("LIVESTACK_CAPABILITIES_FILE") or Path.home() / ".cache/livestack/capabilities.json")


def _identity(path: str) -> list:
    """The program behind ``path``: a snap's launcher never changes, its revision does."""
    real = os.path.realpath(os.path.expanduser(path))
    if os.path.basename(real) == "snap":
        real = os.path.realpath(f"/snap/{os.path.basename(path)}/current")
    try:
        st = os.stat(real)
        return [real, st.st_size, st.st_mtime_ns]
    except OSError:
        return [real, None, None]


def fingerprint(paths) -> list:
    try:
        driver = Path("/proc/driver/nvidia/version").read_text()
    except OSError:
        driver = ""
    return [driver, *[_identity(p) for p in paths]]


def _read() -> dict:
    try:
        rows = json.loads(_file().read_text())
        return rows if isinstance(rows, dict) else {}
    except (OSError, ValueError):
        return {}


def known(now=None) -> dict:
    """``{name: {card id suffix: "proved" | "failed"}}``: only results that still hold."""
    now = time.time() if now is None else now
    out: dict = {}
    for name, cards in _read().items():
        for card, row in cards.items():
            if row["fingerprint"] != fingerprint(row["of"]) or (not row["ok"] and now - row["at"] > RETRY_FAILED_S):
                continue
            out.setdefault(name, {})[card] = "proved" if row["ok"] else "failed"
    return out


def record(name: str, card: str, ok: bool, of) -> None:
    path = _file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        rows = _read()
        rows.setdefault(name, {})[card] = {"ok": ok, "at": time.time(), "of": list(of), "fingerprint": fingerprint(of)}
        tmp = path.with_suffix(f".{os.getpid()}")
        tmp.write_text(json.dumps(rows))
        os.replace(tmp, path)


def prove(name: str, device_id: str, of, command) -> bool:
    """Whether the leased card can do ``name``; runs ``command`` on it only when that is not known."""
    card = device_id.rsplit("/", 1)[-1]
    state = known().get(name, {}).get(card)
    if state is None:
        print(f"Proving {name} on {device_id}", file=sys.stderr, flush=True)
        try:
            ok = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=sys.stderr, timeout=PROOF_S).returncode == 0
        except subprocess.TimeoutExpired:
            ok = False
        record(name, card, ok, of)
        state = "proved" if ok else "failed"
    if state != "proved":
        print(f"{device_id} failed its {name} proof", file=sys.stderr, flush=True)
    return state == "proved"


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("name")
    p.add_argument("--of", action="append", default=[], help="a program the result depends on; repeatable")
    p.add_argument("command", nargs=argparse.REMAINDER)
    a = p.parse_args()
    device = os.environ.get("YAKGRID_DEVICE_ID")
    if not device or not re.fullmatch(r"[a-z0-9-]{1,64}", a.name):
        p.error("run it on a leased card (YAKGRID_DEVICE_ID), with a name of a-z, 0-9 and -")
    command = a.command[1:] if a.command[:1] == ["--"] else a.command
    raise SystemExit(0 if prove(a.name, device, a.of, command) else 1)


if __name__ == "__main__":
    main()
