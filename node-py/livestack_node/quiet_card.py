"""Watch what OTHER processes compute on a leased card, before and while a program runs on it.

`gpu_run --share --quiet` sends this file along with the job, so it needs nothing from the
host's own release. Stdlib only. Two uses, both inside the job's lease:

    quiet_card --tag T --before 5 --limit 20            # exit 75 when the card is busy already
    quiet_card --tag T --limit 20 --patience 20 -- CMD  # run CMD, stop it when a neighbour keeps on

The job uses the card itself, so the card's own utilisation says nothing about its neighbours.
The driver's per-process figures do. A process is ours when its parents lead back to this one,
or when it carries this run's variable in its environment (a snap moves its processes to a
cgroup of their own, a double fork loses its parent). Everything else is a neighbour.

Per-process figures were seen on drivers 550, 580 and 595. zz-dragon's (620.85.02) answers "not
supported": the result is then "unknown", never "quiet".

Results go to stderr as `<tag> {json}`, which gpu_run takes out of the program's own output.
"""
import argparse
import ctypes
import json
import os
import signal
import subprocess
import sys
import threading
import time

REFUSED = 75
STEP_S = 1.0
WINDOW_S = 5.0        # a mean over this long above the limit is a disturbance; shorter bursts are not seen
GAP_S = 5.0           # samples further apart than this leave the time between them unmeasured
MARK = 'HARMONY_QUIET_RUN'
NOT_FOUND = 6         # NVML: no process used the card since the last question


class Nvml:
    """The card's utilisation, as a whole and per process, in percent."""

    class _Sample(ctypes.Structure):
        _fields_ = [('pid', ctypes.c_uint), ('at', ctypes.c_ulonglong), ('sm', ctypes.c_uint),
                    ('mem', ctypes.c_uint), ('enc', ctypes.c_uint), ('dec', ctypes.c_uint)]

    class _Rates(ctypes.Structure):
        _fields_ = [('gpu', ctypes.c_uint), ('memory', ctypes.c_uint)]

    def __init__(self, uuid):
        self.lib = ctypes.CDLL('libnvidia-ml.so.1')
        self.card = ctypes.c_void_p()
        for rc in (self.lib.nvmlInit_v2(),
                   self.lib.nvmlDeviceGetHandleByUUID(uuid.encode(), ctypes.byref(self.card))):
            if rc:
                raise OSError(f'NVML error {rc} for card {uuid or "(none named)"}')
        self.last = int(time.time() * 1e6)

    def read(self):
        """(card, {pid: percent}) since the last call; None for a figure the driver does not give."""
        rates = self._Rates()
        card = None if self.lib.nvmlDeviceGetUtilizationRates(self.card, ctypes.byref(rates)) else rates.gpu
        count, rows = ctypes.c_uint(512), (self._Sample * 512)()
        rc = self.lib.nvmlDeviceGetProcessUtilization(self.card, rows, ctypes.byref(count), ctypes.c_ulonglong(self.last))
        if rc == NOT_FOUND:
            return card, {}
        if rc:
            return card, None
        fresh = [r for r in rows[:count.value] if r.at > self.last and r.sm <= 100]
        self.last = max([self.last, *(r.at for r in fresh)])
        return card, {r.pid: r.sm for r in fresh}


def _parent(pid):
    with open(f'/proc/{pid}/stat', 'rb') as f:
        return int(f.read().rsplit(b')', 1)[1].split()[1])


class Whose:
    """Whether a process is ours: True, False, or `gone` when it ended before it could be looked at."""

    def __init__(self, root, tag, gone=None):
        self.root, self.mark, self.gone, self.known, self.names = root, f'{MARK}={tag}'.encode(), gone, {}, {}

    def __call__(self, pid):
        if pid not in self.known:
            answer = self._look(pid)
            if answer is None:
                return self.gone
            self.known[pid] = answer
        return self.known[pid]

    def _look(self, pid):
        try:
            with open(f'/proc/{pid}/comm') as f:
                self.names[pid] = f.read().strip()
            at = pid
            while at > 1:
                if at == self.root:
                    return True
                at = _parent(at)
        except (OSError, ValueError, IndexError):
            if not os.path.exists(f'/proc/{pid}'):
                return None
        try:
            with open(f'/proc/{pid}/environ', 'rb') as f:
                return self.mark in f.read().split(b'\0')
        except FileNotFoundError:
            return None
        except OSError:         # another user's
            return False


class Watch:
    """The neighbours' load over time, and what may be said about it."""

    def __init__(self, limit, patience):
        self.limit, self.patience = limit, patience
        self.rows = []          # (from, to, neighbours' percent or None when not known)
        self.busiest = {}

    def add(self, since, now, card, processes, whose):
        neighbours = None
        if processes is not None and now - since <= GAP_S:
            shares = {pid: (whose(pid), sm) for pid, sm in processes.items()}
            neighbours = min(100, sum(sm for ours, sm in shares.values() if ours is False))
            unowned = sum(sm for ours, sm in shares.values() if ours is None)
            for pid, (ours, sm) in shares.items():
                if ours is False and sm:
                    name = whose.names.get(pid, str(pid))
                    self.busiest[name] = self.busiest.get(name, 0) + sm * (now - since)
            # Use nobody can be named for: too much of it, and the card cannot be called quiet.
            if unowned >= self.limit > neighbours or (card or 0) >= 50 and not any(processes.values()):
                neighbours = None
        self.rows.append((since, now, neighbours))

    def mean(self, seconds, end=None):
        """The neighbours' mean over the last `seconds`, or None without that much measured."""
        end = self.rows[-1][1] if end is None and self.rows else end
        total = covered = 0.0
        for since, to, sm in reversed(self.rows):
            if end is None or to <= end - seconds:
                break
            if to <= end and sm is not None:
                part = to - max(since, end - seconds)
                total, covered = total + sm * part, covered + part
        return total / covered if covered >= .8 * seconds else None

    def over(self):
        return (self.mean(self.patience) or 0) >= self.limit

    def report(self, begun):
        spans, worst = [], None
        for _, to, _sm in self.rows:
            mean = self.mean(WINDOW_S, to)
            if mean is None:
                continue
            worst = max(worst or 0, mean)
            if mean >= self.limit:
                start, stop = max(0, to - WINDOW_S - begun), to - begun
                if spans and start <= spans[-1][1]:
                    spans[-1][1] = stop
                else:
                    spans.append([start, stop])
        known = [(to - since, sm) for since, to, sm in self.rows if sm is not None]
        seconds, asked = sum(s for s, _ in known), sum(to - since for since, to, _ in self.rows)
        measured = seconds / asked if asked else 0
        verdict = 'disturbed' if spans else 'quiet' if worst is not None and measured >= .9 else 'unknown'
        # The load over time, so that a caller can lay it beside its own measurements.
        every = max(WINDOW_S, asked / 120)
        course = [self.mean(every, begun + every * (k + 1)) for k in range(int(asked / every))]
        top = sorted(self.busiest, key=self.busiest.get, reverse=True)[:3]
        return {'verdict': verdict, 'limit': self.limit,
                'neighbours_mean': round(sum(s * sm for s, sm in known) / seconds, 1) if seconds else None,
                'neighbours_worst': None if worst is None else round(worst, 1),
                'disturbed_s': [[round(a), round(b)] for a, b in spans[:20]],
                'every_s': round(every, 1),
                'course': [None if m is None else round(m) for m in course], 'measured': round(measured, 2), 'neighbours': top}


def before(read, whose, limit, seconds, clock=time.monotonic, sleep=time.sleep):
    """The report on a card nothing of ours uses yet. Without per-process figures the card's own will do."""
    watch = Watch(limit, seconds)
    begun = last = clock()
    while last - begun < seconds:
        sleep(STEP_S)
        now = clock()
        card, processes = read()
        if processes is None and card is not None:
            processes = {0: card}
        watch.add(last, now, card, processes, whose)
        last = now
    mean = watch.mean(last - begun)
    verdict = 'unknown' if mean is None else 'busy' if mean >= limit else 'quiet'
    return {**watch.report(begun), 'verdict': verdict, 'neighbours_mean': mean and round(mean, 1), 'before': True}


def supervise(command, read, watch, *, stop, tag):
    """Run `command`, stop it once the neighbours have been over the limit for the patience given."""
    told = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: told.set())
    child = subprocess.Popen(command, env={**os.environ, MARK: tag})
    whose = Whose(child.pid, tag)
    begun = last = time.monotonic()
    ended, stopped = None, False
    try:
        while ended is None and not told.is_set():
            try:
                ended = child.wait(timeout=STEP_S)
            except subprocess.TimeoutExpired:
                pass
            now = time.monotonic()
            card, processes = read()
            watch.add(last, now, card, processes, whose)
            last = now
            if ended is None and stop and watch.over():
                stopped = True
                break
    finally:
        # The child shares this process group, which the lease's runner clears as well once this one has ended.
        if ended is None:
            child.terminate()
            try:
                child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
    report = watch.report(begun)
    if stopped:
        report['verdict'] = 'disturbed'
    return {**report, 'seconds': round(last - begun), 'stopped': stopped,
            'interrupted': ended is None and not stopped, 'exit': ended}


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--tag', required=True)
    p.add_argument('--limit', type=float, required=True)
    p.add_argument('--before', type=float, default=0, metavar='SECONDS')
    p.add_argument('--patience', type=float, default=20)
    p.add_argument('--no-stop', action='store_true')
    p.add_argument('command', nargs=argparse.REMAINDER)
    a = p.parse_args()
    command = a.command[1:] if a.command[:1] == ['--'] else a.command
    try:
        read = Nvml(os.environ.get('CUDA_VISIBLE_DEVICES', '')).read
    except (OSError, AttributeError) as error:      # no such library, or one without these calls
        print(f'This card cannot be watched: {error}', file=sys.stderr)
        read = lambda: (None, None)
    if a.before:
        report = before(read, Whose(0, a.tag, gone=False), a.limit, a.before)
        status = REFUSED if report['verdict'] == 'busy' else 0
    else:
        report = supervise(command, read, Watch(a.limit, a.patience), stop=not a.no_stop, tag=a.tag)
        status = REFUSED if report['exit'] is None else report['exit'] if report['exit'] >= 0 else 128 - report['exit']
    print(a.tag, json.dumps(report), file=sys.stderr, flush=True)
    raise SystemExit(status)


if __name__ == '__main__':
    main()
