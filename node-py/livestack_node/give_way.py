"""Run a long GPU job only while nobody needs the host, and get out of the way at once when somebody does.

    python -m livestack_node.give_way --owner NAME --gib 10 -- python train.py ...

A shared reservation (`exclusive_run --shared`) is never pushed out for live work, so a training job can turn callers
away. This waits until the host has been quiet, starts the job under such a reservation, and stops it as soon as the
broker has anything to do that is not the job's own: a request (also one still waiting, or one for the whole card), a
load, an eviction, a planned restart. Then it waits for quiet again. A broker that does not answer counts as busy.
THE JOB MUST SAVE ITS PROGRESS AND RESUME BY ITSELF: it is stopped without warning, many times.

It sees what the host broker decides. Chat with a model that is already loaded may not pass the broker: on a host
that serves chat, add that log with --also."""
import argparse
import glob
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request

LIVE = ("grant", "defer", "load", "evict", "share")


class Log:
    """New lines of a growing file, across rotation."""
    def __init__(self, path):
        self.path, self.at, self.ino, self.part = path, 0, None, b""
        try:
            s = os.stat(path); self.at, self.ino = s.st_size, s.st_ino
        except OSError:
            pass

    def new(self):
        try:
            s = os.stat(self.path)
        except OSError:
            return []
        if s.st_ino != self.ino or s.st_size < self.at:
            self.ino, self.at, self.part = s.st_ino, 0, b""
        if s.st_size == self.at:
            return []
        with open(self.path, "rb") as f:
            f.seek(self.at); b = self.part + f.read()
            self.at = f.tell()
        *whole, self.part = b.split(b"\n")
        return whole


def live(line, owner):
    """What this record says somebody else needed, or None."""
    try:
        r = json.loads(line)
    except ValueError:
        return None
    if "decision" in r and r["decision"] not in LIVE:
        return None
    if (r.get("request") or {}).get("owner") == owner or r.get("owner") == owner:
        return None
    return f"{r.get('decision', 'request')} {r.get('kind') or r.get('unit') or ''}".strip()


class Broker:
    """What the broker is doing right now. A claim on the whole card shows only here, never in the log."""
    def __init__(self, url, owner=None):
        self.url, self.owner, self.missed = url, owner, 0

    def busy(self):
        try:
            with urllib.request.urlopen(self.url + "/yakgrid/admissions", timeout=2) as r:
                a = json.load(r)
            with urllib.request.urlopen(self.url + "/yakgrid/device-leases", timeout=2) as r:
                held = [x for x in json.load(r)["device_leases"] if x.get("owner") != self.owner]
        except (OSError, ValueError):
            self.missed += 1
            return "the broker does not answer" if self.missed >= 3 else None
        self.missed = 0
        return ("a request in progress" if a["in_progress"] else "a planned restart" if a["draining"] or a["restarts"]
                else "the card is claimed" if held else None)


def last_use(path):
    """When the file last changed: a safe stand-in for the last live request before we started."""
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


def say(state, **kw):
    print(json.dumps(dict(state=state, at=round(time.time()), **kw)), file=sys.stderr, flush=True)


def stop(child):
    """End the reservation's whole process; it stops the job's group and then releases the lease."""
    child.send_signal(signal.SIGTERM)
    try:
        child.wait(timeout=15)
    except subprocess.TimeoutExpired:
        child.kill(); child.wait()


def run(start, paths, owner, quiet, busy=lambda: None, poll=.25, clock=time.time, sleep=time.sleep):
    """start() -> a child process. Returns the job's exit status once it ends by itself."""
    logs = [Log(p) for p in paths]
    seen = max([last_use(p) for p in paths], default=0.0)
    while True:
        say("waiting", quiet_for=round(clock() - seen), need=quiet)
        while clock() - seen < quiet:
            sleep(min(5.0, max(poll, quiet - (clock() - seen))))
            if busy() or any([live(l, owner) for g in logs for l in g.new()]):
                seen = clock()
        child, why, t = start(), None, clock()
        say("running", pid=child.pid)
        try:
            while child.poll() is None and not why:
                sleep(poll)
                why = next((w for g in logs for l in g.new() if (w := live(l, owner))), None) or busy()
        finally:
            if child.poll() is None:
                stop(child)
        if why:
            seen = clock(); say("gave way", to=why, ran_s=round(seen - t)); continue
        if child.returncode != 75:                  # 75: the broker had no room just now
            say("ended", status=child.returncode); return child.returncode
        sleep(30)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--owner", required=True); p.add_argument("--gib", type=float, required=True)
    p.add_argument("--quiet", type=float, default=600, help="seconds without live work before (re)starting")
    p.add_argument("--also", nargs="*", default=[], help="more logs that mean live work")
    p.add_argument("--broker", default="http://127.0.0.1:8799"); p.add_argument("command", nargs=argparse.REMAINDER)
    a = p.parse_args(); cmd = a.command[1:] if a.command[:1] == ["--"] else a.command
    paths = glob.glob(os.path.expanduser("~/.cache/livestack/decisions-*.jsonl")) + a.also
    if not cmd or not paths:
        sys.exit("a command and a broker decision log are required: without the log this cannot know when to stop")
    with urllib.request.urlopen(a.broker + "/status", timeout=10) as r:
        card = next(iter(json.load(r)["local_gpus"]["cards"]))
    host = socket.gethostname()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))     # so that the job is stopped with us

    def start():
        return subprocess.Popen([sys.executable, "-m", "livestack_node.exclusive_run", "--device-id", f"{host}/{card}",
                                 "--owner", a.owner, "--shared", "--min-free-gib", str(a.gib), "--", *cmd], start_new_session=True)
    sys.exit(run(start, paths, a.owner, a.quiet, Broker(a.broker.rstrip("/"), a.owner).busy))


if __name__ == "__main__":
    main()
