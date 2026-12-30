"""The detectors: each looks at one thing and tells `faults.FaultBook` what it saw.

They run on their own thread (`FaultWatch`), so a stuck driver or a dead host never holds a plan.
A new kind of fault is a new class here with a ``check()``; nothing that places work changes.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

from .meters import bounded_run

# NVIDIA's Xid catalogue, by "immediate action" (docs.nvidia.com/deploy/xid-errors, read 2026-12-30):
# those whose action is a GPU reset, a reboot or a look at the hardware. All others (13, 31, 43, 45 ...)
# ask for the application to be restarted or are notes; they change nothing here.
FATAL_XIDS = frozenset({46, 48, 62, 64, 79, 95, 110, 119, 120, 140, 143, 156, 158, 161, 166, 167, 169, 171, 172, 173,
                        175, 177, 179, 180, 181, 182, 184, 185})
_XID = re.compile(r"NVRM: Xid \(PCI:([0-9A-Fa-f:.]+)\): (\d+)(.*)")
CARD_QUERY = "uuid,pci.bus_id,gpu_recovery_action"


def pci_key(text: str) -> str:
    """`00000000:01:00.0` and `0000:01:00` are one card."""
    parts = text.lower().split(".")[0].split(":")
    return ":".join([parts[-3][-4:].rjust(4, "0"), *parts[-2:]]) if len(parts) >= 3 else text.lower()


def read_xid(line: str) -> Optional[Tuple[str, int, str, bool]]:
    """(pci, number, text, fatal), or None for a line that is no Xid."""
    m = _XID.search(line)
    if not m:
        return None
    number, text = int(m.group(2)), m.group(3).strip(" ,")
    fatal = number in FATAL_XIDS
    if number == 154:                   # it announces the action the driver now wants
        fatal = bool(re.search(r"to 0x[0-9a-f]+ \([^)]*(reset|reboot)", text, re.I))
    return pci_key(m.group(1)), number, text, fatal


def device_suffix(uuid: str) -> str:
    return hashlib.sha256(uuid[4:].encode()).hexdigest()[:8]    # as `facade.resolve_device_id`


class GpuDetector:
    """Does the driver answer, is every known card there, does one ask for a reset, any fatal Xid?"""

    every_s = 15.0

    def __init__(self, book, host: str, run: Callable = bounded_run, clock: Callable[[], float] = time.time,
                 log: Callable[[str], None] = lambda *_: None):
        self.book, self.host, self.run, self.clock, self.log = book, host, run, clock, log
        self.log_state = "not read yet"
        self.fields = CARD_QUERY

    def part(self, device: str) -> str:
        return f"device:{device}"

    def left_alone(self, device: str) -> bool:
        """Opening a crashed card runs its failing start again (every 5 s on zz-dragon). Until a
        person returns it nobody here opens it."""
        return not self.book.comes_back(self.part(device))

    def check(self) -> None:
        known = dict(self.book.cards)
        quiet = [d for d in known if self.left_alone(d)]
        if known and len(quiet) == len(known):
            return
        if quiet:                       # name the others, so the query does not open the bad one
            for device in (d for d in known if d not in quiet):
                self._ask({device: known[device]}, ["-i", known[device]["uuid"]])
            return
        if not self._ask(known, []) and len(known) > 1:
            for device, card in known.items():      # one bad card can fail the query for all
                self._ask({device: card}, ["-i", card["uuid"]])

    def _ask(self, cards: Dict[str, dict], which: List[str]) -> bool:
        """Probe and report on ``cards``. False: a general failure that names no card, when it could be asked by card."""
        try:
            status, out, err = self.run(["nvidia-smi", *which, f"--query-gpu={self.fields}", "--format=csv,noheader"], 10.0)
        except FileNotFoundError:
            return True                 # no NVIDIA driver here
        if status not in (0, None) and "gpu_recovery_action" in out + err and self.fields == CARD_QUERY:
            self.fields = "uuid,pci.bus_id"
            return self._ask(cards, which)
        rows = [[v.strip() for v in line.split(",")] for line in out.splitlines() if line.startswith("GPU-")]
        said = (err or out).strip().replace("\n", " ")[:200]
        if status != 0 and not rows:
            if not which and len(cards) > 1:
                return False
            gone = status is not None and re.search(r"no devices were found|unable to determine the device handle|gpu is lost", said, re.I)
            for device in cards:
                if gone:
                    self.book.observe(self.part(device), "driver", False, "card-gone", said, hard=True, confirm_s=60)
                elif status is not None and "version mismatch" in said.lower():
                    # The driver was upgraded under it: what is loaded still runs, new programs cannot start.
                    self.book.observe(self.part(device), "driver", False, "driver-replaced", said, confirm_s=45)
                else:                   # hung, or not loaded yet: may pass by itself
                    self.book.observe(self.part(device), "driver", False, "driver-hung" if status is None else "driver-failed",
                                      said, confirm_s=45)
            return True
        seen = set()
        for row in rows:
            device = f"{self.host}/{device_suffix(row[0])}"
            seen.add(device)
            card = {"uuid": row[0], "pci": pci_key(row[1])}
            if self.book.cards.get(device) != card:
                self.book.cards[device] = card
                self.book.save()
            wants = row[2] if len(row) > 2 else ""
            if re.search(r"reset|reboot", wants, re.I):
                self.book.observe(self.part(device), "driver", False, "reset-required", f"the driver asks for: {wants}", hard=True)
            else:
                self.book.observe(self.part(device), "driver", True)
        for device in set(cards) - seen:
            self.book.observe(self.part(device), "driver", False, "card-gone", "the driver no longer lists this card", hard=True, confirm_s=60)
        return True

    def kernel_line(self, line: str) -> None:
        """One line of `journalctl -o short-unix`: `<seconds> <host> kernel: NVRM: Xid ...`."""
        got = read_xid(line)
        if got is None:
            return
        pci, number, text, fatal = got
        try:
            at = float(line.split(None, 1)[0])
        except ValueError:
            at = self.clock()
        if at <= self.book.xid_at:
            return                      # judged before this broker started
        self.book.xid_at = at
        device = next((d for d, c in self.book.cards.items() if c["pci"] == pci), f"{self.host}/pci-{pci}")
        person = (self.book.parts.get(self.part(device)) or {}).get("person") or {}
        self.log(f"[faults] {device}: Xid {number}{' (fatal)' if fatal else ''}: {text[:160]}")
        if fatal and not (person.get("action") == "return" and at <= person["at"]):
            self.book.observe(self.part(device), "xid", False, "xid", f"Xid {number}: {text}", sure=True, hard=True)
        else:
            self.book.save()

    def follow_kernel(self, stop: threading.Event, popen: Callable = subprocess.Popen) -> None:
        """Read the kernel log for as long as the broker runs. Where its user may not, say so: the
        driver's own answers still find the fault, tens of seconds later."""
        while not stop.is_set():
            since = self.book.xid_at or self.clock() - 600
            try:
                child = popen(["journalctl", "-k", "-f", "--no-tail", "-o", "short-unix", "--since", f"@{int(since)}"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                              errors="replace", start_new_session=True)
            except OSError as e:
                self.log_state = f"cannot be read: {e}"
                return
            for line in child.stdout:
                self.log_state = "read"
                if "NVRM: Xid" in line:
                    try:
                        self.kernel_line(line)
                    except Exception as e:
                        self.log(f"[faults] a kernel line was not understood ({type(e).__name__}: {e}): {line[:200]}")
            child.wait()
            stop.wait(30)

    def kernel_readable(self) -> None:
        """`journalctl -k` prints nothing and exits 0-or-1 when its user may not see the kernel."""
        try:
            _status, out, _err = self.run(["journalctl", "-k", "-n", "1", "-o", "cat"], 60.0)
        except OSError as e:
            self.log_state = f"cannot be read: {e}"
            return
        self.log_state = "read" if out.strip() else ("this user may not read the kernel log (group systemd-journal); "
                                                     "a fatal Xid is found through nvidia-smi only")
        if self.log_state != "read":
            self.log(f"[faults] {self.log_state}")


class HostDetector:
    """Are the other hosts and their brokers there? ``reach`` is this broker's own links; ``said`` is
    what each other broker published about its links."""

    every_s = 15.0

    def __init__(self, book, hosts: Callable[[], List[str]], reach: Callable[[], Dict[str, dict]],
                 said: Callable[[], Dict[str, Dict[str, str]]]):
        self.book, self.hosts, self.reach, self.said = book, hosts, reach, said

    def check(self) -> None:
        reach, said = self.reach(), self.said()
        for host in self.hosts():
            how = (reach.get(host) or {}).get("how")
            part, broker = f"host:{host}", f"service:{host}/harmony-broker"
            if how is None:
                continue
            if how == "ok":
                self.book.observe(part, "link", True)
                self.book.observe(broker, "link", True)
                self.book.host_is_back(host, reach[host].get("boot_id"))
            elif how in ("refused", "hung"):    # the machine answered; its broker did not
                self.book.observe(part, "link", True)
                self.book.observe(broker, "link", False, "broker-" + ("down" if how == "refused" else "hung"),
                                  reach[host].get("error") or how, confirm_s=120)
            else:
                others = [h for h in self.hosts() if h != host]
                seen = [h for h in others if (reach.get(h) or {}).get("how") == "ok"]
                agree = [h for h in seen if said.get(h, {}).get(host) == "unreachable"]
                deny = [h for h in seen if said.get(h, {}).get(host) in ("ok", "refused", "hung")]
                if len(seen) * 2 <= len(others):
                    ok, detail = None, f"this broker reaches only {len(seen)} of {len(others)} other hosts; it may be its own network"
                elif deny:
                    ok, detail = None, f"{', '.join(deny)} can reach it; only the path from here is broken"
                elif not agree:
                    ok, detail = None, "no other broker says it is unreachable"
                else:
                    ok, detail = False, f"unreachable from here and from {', '.join(agree)}"
                self.book.observe(part, "link", ok, "unreachable", detail, confirm_s=180)


class DiskDetector:
    """Can this host still write where Harmony keeps its files? In a child: a dead disk hangs whoever asks."""

    every_s = 30.0
    SCRIPT = ("import os,sys,tempfile\nwith tempfile.TemporaryFile(dir=sys.argv[1]) as f:\n"
              " f.write(b'x'*4096); f.flush(); os.fsync(f.fileno())\n")

    def __init__(self, book, host: str, path: str, run: Callable = bounded_run, usage: Callable = shutil.disk_usage,
                 min_free: Optional[float] = None):
        self.book, self.host, self.path, self.run, self.usage = book, host, path, run, usage
        self.min_free = min_free if min_free is not None else float(os.environ.get("LIVESTACK_FAULT_DISK_GIB", "1")) * 2 ** 30

    def check(self) -> None:
        part = f"host:{self.host}"
        status, _out, err = self.run([sys.executable, "-c", self.SCRIPT, self.path], 20.0)
        if status != 0:
            why = (err.strip().splitlines() or ["the write failed"])[-1]
            self.book.observe(part, "disk", False, "disk", f"cannot write {self.path}: {why}", confirm_s=60)
            return
        free = self.usage(self.path).free
        self.book.observe(part, "disk", free >= self.min_free, "disk", f"{free / 2**30:.2f} GiB free at {self.path}", confirm_s=60)


class MemoryDetector:
    """Out of memory and stalled for minutes: both, because a full cache alone is normal."""

    every_s = 30.0

    def __init__(self, book, host: str, proc: str = "/proc"):
        self.book, self.host, self.proc = book, host, proc

    def check(self) -> None:
        try:
            with open(f"{self.proc}/meminfo") as fh:
                info = {k: int(v.split()[0]) for k, v in (line.split(":", 1) for line in fh)}
            with open(f"{self.proc}/pressure/memory") as fh:
                stall = next(float(re.search(r"avg60=([\d.]+)", l).group(1)) for l in fh if l.startswith("full"))
        except (OSError, ValueError, KeyError, StopIteration, AttributeError):
            return                      # no Linux, or no pressure figures: no opinion
        share = info["MemAvailable"] / info["MemTotal"]
        self.book.observe(f"host:{self.host}", "memory", not (share < 0.03 and stall > 20), "memory",
                          f"{share:.1%} of memory available, everything stalled {stall:.0f}% of the last minute", confirm_s=180)


class Outcomes:
    """Bad job or bad node? Each load and each `gpu_run` program leaves (job, part, ok).

    A failure counts against a part only when the same job worked somewhere else in the last day. A
    job that works nowhere is a bad job, however many cards it visits. Two such jobs in a row
    without a success between them accuse the card; three failed loads of one model accuse that
    model's service there."""

    every_s = 30.0
    DAY = 86400.0
    RECENT = 1800.0

    def __init__(self, book, clock: Callable[[], float] = time.time, elsewhere: Callable[[], List[dict]] = lambda: [],
                 other_copy: Callable[[str, str], bool] = lambda _part, _job: False):
        self.book, self.clock, self.elsewhere, self.other_copy = book, clock, elsewhere, other_copy
        self.rows: List[dict] = []
        self.lock = threading.Lock()

    def add(self, job: str, part: str, ok: bool, detail: str = "") -> None:
        with self.lock:
            now = self.clock()
            self.rows = [r for r in self.rows if now - r["at"] < self.DAY][-999:]
            self.rows.append({"job": job[:200], "part": part, "ok": bool(ok), "at": now, "detail": detail[:160]})

    def published(self) -> List[dict]:
        """The last word per job and part: enough for the others to tell a bad job."""
        with self.lock:
            last = {(r["job"], r["part"], r["ok"]): r for r in self.rows}
        return sorted(last.values(), key=lambda r: r["at"])[-200:]

    def bad_jobs(self) -> List[str]:
        failed, worked = {}, set()
        for r in self._all():
            worked.add(r["job"]) if r["ok"] else failed.setdefault(r["job"], set()).add(r["part"])
        return sorted(j for j, parts in failed.items() if len(parts) >= 2 and j not in worked)

    def _all(self) -> List[dict]:
        now = self.clock()
        good = [r for r in self.elsewhere() if isinstance(r, dict) and isinstance(r.get("job"), str) and isinstance(r.get("part"), str)
                and isinstance(r.get("at"), (int, float)) and now - r["at"] < self.DAY and isinstance(r.get("ok"), bool)]
        with self.lock:
            return good + list(self.rows)

    def check(self) -> None:
        now, rows, bad = self.clock(), self._all(), set(self.bad_jobs())
        worked: Dict[str, set] = {}
        for r in rows:
            if r["ok"]:
                worked.setdefault(r["job"], set()).add(r["part"])
        with self.lock:
            mine = list(self.rows)
        for part in {r["part"] for r in mine}:
            run: List[dict] = []            # the failures since the last success there
            for r in sorted((r for r in mine if r["part"] == part), key=lambda r: r["at"]):
                run = [] if r["ok"] else run + [r]
            quiet = self.RECENT * 2 ** max(0, len((self.book.parts.get(part) or {}).get("fences") or []) - 1)
            run = [r for r in run if now - r["at"] < quiet and r["job"] not in bad]
            if part.startswith("device:"):
                run = [r for r in run if worked.get(r["job"], set()) - {part}]
                guilty = len({r["job"] for r in run}) >= 2
            else:
                guilty = len(run) >= 3
            if not guilty:
                self.book.observe(part, "outcomes", True)
                continue
            jobs = sorted({r["job"] for r in run})
            hold = None if part.startswith("device:") or self.other_copy(part, jobs[0]) else \
                "no other node can serve this; taking it out would leave none"
            self.book.observe(part, "outcomes", False, "jobs-fail-here", f"{len(run)} failures in a row here ({', '.join(jobs)[:120]}); "
                              f"last: {run[-1]['detail']}", sure=True, hold=hold)


class FaultWatch:
    """Runs the detectors and the proofs. One that raises is logged and tried again; it stops nothing."""

    def __init__(self, book, detectors: List, *, log: Callable[[str], None] = lambda *_: None,
                 busy: Callable[[str], Optional[str]] = lambda _device: None, popen: Callable = subprocess.Popen,
                 clock: Callable[[], float] = time.monotonic):
        self.book, self.detectors, self.log, self.busy, self.popen, self.clock = book, detectors, log, busy, popen, clock
        self.stop = threading.Event()
        self.due: Dict[int, float] = {}
        self.proving: Dict[str, dict] = {}

    def once(self) -> None:
        for i, d in enumerate(self.detectors):
            if self.clock() < self.due.get(i, 0.0):
                continue
            self.due[i] = self.clock() + d.every_s
            try:
                d.check()
            except Exception as e:
                self.log(f"[faults] {type(d).__name__} could not look: {type(e).__name__}: {e}")
        self.book.tick()
        for part, rec in list(self.book.parts.items()):
            # Soft faults only: a hard one never reaches PROVING without a person.
            had = rec["proof"]          # one that could not run (no memory free, say) is tried again
            if (self.book.needs_proof(part, rec) and (not had or had["ok"] is None and self.book.clock() - had["at"] > 600)
                    and part not in self.proving and not self.busy(part[7:])
                    and self.book.clock() - rec["ok_since"] >= self.book.prove_s(part, rec) / 2):
                self._prove(part, 5.0, "detector", long=False)

    def start(self) -> None:
        def loop():
            while not self.stop.wait(1.0):
                try:
                    self.once()
                except Exception as e:
                    self.log(f"[faults] watch error: {type(e).__name__}: {e}")
        threading.Thread(target=loop, name="harmony-faults", daemon=True).start()
        for d in self.detectors:
            if isinstance(d, GpuDetector) and sys.platform.startswith("linux") and shutil.which("journalctl"):
                threading.Thread(target=d.kernel_readable, daemon=True).start()
                threading.Thread(target=d.follow_kernel, args=(self.stop,), name="harmony-xid", daemon=True).start()

    def prove(self, part: str, minutes: float, by: str) -> dict:
        """The sustained proof, asked for by name. Only on a card nobody can be given."""
        from .faults import Refused
        if not isinstance(minutes, (int, float)) or not 5 <= minutes <= 120:
            raise Refused("a sustained proof runs 5 to 120 minutes")
        if not part.startswith("device:") or part[7:] not in self.book.cards:
            raise Refused("only a card of this host can be proved, on this host's broker")
        if not self.book.out(part):
            raise Refused(f"{part} is in service; `repair` it first: a proof can crash a card")
        holder = self.busy(part[7:])
        if holder:
            raise Refused(f"{part} is still in use by {holder}")
        if part in self.proving:
            raise Refused(f"{part} is being proved since {time.ctime(self.proving[part]['at'])}")
        self._prove(part, minutes * 60, by, long=True)
        return {"part": part, "started": True, "minutes": minutes}

    def _prove(self, part: str, seconds: float, by: str, *, long: bool) -> None:
        card = self.book.cards.get(part[7:])
        if card is None:
            self.book.note_proof(part, None, "this broker has never seen the card", by=by, long=long)
            return
        self.proving[part] = {"at": time.time(), "seconds": seconds, "by": by}
        self.log(f"[faults] proving {part} for {seconds:.0f} s, asked by {by}")

        def work():
            ok, detail = None, "the proof ended without an answer"
            try:
                child = self.popen([os.environ.get("LIVESTACK_PROOF_PYTHON") or sys.executable, "-m", "livestack_node.gpu_proof",
                                    "--seconds", f"{seconds:g}", "--size", "6144" if long else "2048"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, text=True, start_new_session=True,
                                   env={**os.environ, "CUDA_VISIBLE_DEVICES": card["uuid"],
                                        "PYTHONPATH": os.path.dirname(os.path.dirname(os.path.abspath(__file__)))})
                try:
                    status = child.wait(timeout=seconds + 180)
                    lines = child.stdout.read().strip().splitlines()    # one short line; the pipe cannot fill
                    if lines:
                        got = json.loads(lines[-1])
                        ok, detail = got["ok"], str(got["detail"])
                    elif status < 0:
                        ok, detail = False, f"the proof was killed by signal {-status}"
                except subprocess.TimeoutExpired:
                    child.kill()                                        # and never waited for: see bounded_run
                    ok, detail = False, "the proof hung on the card"
            except Exception as e:
                detail = f"{type(e).__name__}: {e}"
            finally:
                self.book.note_proof(part, ok, detail, by=by, long=long)
                self.proving.pop(part, None)
        threading.Thread(target=work, name="harmony-proof", daemon=True).start()
