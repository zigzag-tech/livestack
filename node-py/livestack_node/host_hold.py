"""Hold host RAM and cores in the machine's Harmony ledger while one program runs.

`host_run` starts this on the chosen host inside a transient user unit whose cgroup already
caps memory and CPU. It admits against what the host shows NOW, under a lock so two runs
cannot both take the same room, writes the claim where the host broker and the workload
workers read it (`host_ledger`, kind ``attempt``), runs the program, and drops the claim.
Its standard input is the caller's connection: when that closes, the program is stopped, so
a dropped caller never leaves one running. Stdlib only, and only `host_ledger`/`hostview`
from the host's own release: `host_run` sends this file along.
"""
import argparse
import fcntl
import os
import signal
import subprocess
import sys
import threading
import time

REFUSED = 75
GIB = 2 ** 30
TTL_S = 90.0
RAM_RESERVE_GIB = 4.0


def mem_available(path='/proc/meminfo'):
    with open(path) as f:
        for line in f:
            if line.startswith('MemAvailable:'):
                return int(line.split()[1]) * 1024
    raise OSError('MemAvailable is not reported')


def refusal(ram_gib, cpus, *, available, outstanding, cores, load, held_cpus):
    """Why this host cannot take the claim now, or None. Cores are free only when neither the
    load nor an admitted claim uses them: a job that is still starting shows no load."""
    room = (available - outstanding) / GIB - RAM_RESERVE_GIB
    if room < ram_gib:
        return f'{room:.1f} GiB of RAM free of claims, the job needs {ram_gib:g}'
    free = cores - max(load, held_cpus)
    if free < cpus:
        return f'{free:.1f} cores free of claims, the job needs {cpus:g}'
    return None


def main():
    from livestack_node.host_ledger import HostLedger
    from livestack_node.hostview import attempt_memory
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--attempt', required=True)
    p.add_argument('--owner', required=True)
    p.add_argument('--ram-gib', type=float, required=True)
    p.add_argument('--cpus', type=float, required=True)
    p.add_argument('--max-seconds', type=float, required=True)
    p.add_argument('--marker', required=True)
    p.add_argument('command', nargs=argparse.REMAINDER)
    a = p.parse_args()
    command = a.command[1:] if a.command[:1] == ['--'] else a.command
    ledger = HostLedger()
    claim = dict(claim_bytes=int(a.ram_gib * GIB), cpus=a.cpus, worker='host-run', owner=a.owner)
    ledger.path.mkdir(parents=True, exist_ok=True)
    with open(ledger.path / '.host-run.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        why = refusal(a.ram_gib, a.cpus, available=mem_available(), cores=os.cpu_count() or 1, load=os.getloadavg()[0],
                      outstanding=ledger.attempt_outstanding_bytes(attempt_memory()),
                      held_cpus=sum(float(e.get('cpus') or 0) for e in ledger.entries('attempt')))
        if why:
            print(why, file=sys.stderr, flush=True)
            raise SystemExit(REFUSED)
        ledger.put('attempt', a.attempt, TTL_S, **claim)
    print(a.marker, file=sys.stderr, flush=True)
    child = subprocess.Popen(command, stdin=subprocess.DEVNULL, start_new_session=True)
    ended = threading.Event()

    def stop(*_):
        if ended.is_set():
            return
        ended.set()
        for sig, wait in ((signal.SIGTERM, 10), (signal.SIGKILL, 0)):
            try:
                os.killpg(child.pid, sig)
            except ProcessLookupError:
                return
            if wait:
                try:
                    child.wait(wait)
                except subprocess.TimeoutExpired:
                    pass

    def connection():
        while os.read(0, 4096):
            pass
        stop()

    signal.signal(signal.SIGTERM, stop)
    threading.Thread(target=connection, daemon=True).start()
    deadline = time.monotonic() + a.max_seconds
    try:
        while True:
            try:
                status = child.wait(TTL_S / 3)
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() > deadline:
                    print(f'stopped at --max-seconds {a.max_seconds:g}', file=sys.stderr, flush=True)
                    stop()
                ledger.put('attempt', a.attempt, TTL_S, **claim)
    finally:
        ledger.drop('attempt', a.attempt)
    raise SystemExit(status if status >= 0 else 128 - status)


if __name__ == '__main__':
    main()
