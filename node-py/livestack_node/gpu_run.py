"""Run a program on a GPU that Harmony chooses from a stated need.

    python -m livestack_node.gpu_run --owner histo-shapes --vram-gib 22 --ram-gib 16 \\
        --disk-gib 50 --path '~/histo/.cache/unified/r11' --max-seconds 36000 \\
        --workdir '~/histo' -- .venv-serve/bin/python -u training/...

There is no flag for a host or a card. The broker ranks the fleet (`POST /harmony/gpu/plan`),
the program starts on the chosen host under `fenced_exclusive_run` (same lease, heartbeat,
drain and warm fence), and if that card is taken first the fleet is asked again until
`--wait-seconds`. `--plan` prints the ranking and runs nothing.

The job is a transient systemd user unit on the chosen host, so a dropped connection does
not leave a program running outside its lease; interrupting this command stops the unit,
which stops the program and then releases the card. Code and data are the caller's: `--path`
limits the choice to hosts that have them, `--before`/`--after` move what changes once the
host is known. `--before` runs before the lease is asked for, so copying, installing and
downloading hold no card.

Standard input is kept and given whole to every attempt, so a card that refuses the job does
not swallow it. A card that fails is taken out of service by its broker: a job still waiting is
planned again, and one that was running ends with status 76 ("device-lost") unless `--repeatable`
says that running it a second time from the start is safe.

Any broker can answer for the whole fleet: this machine's own is asked first, then those in
the fleet list, so a machine without a broker needs no address either.
"""
import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

REFUSED = 75          # exclusive_run's exit status when the lease is refused or lost
DEVICE_LOST = 76      # and when the card failed under the program
CARD_WAIT_S = 120.0   # how long one chosen card may take to drain before the fleet is asked again
REPLAN_S = 30.0


def plan(brokers, owner, need):
    """The first answer among `brokers`, with the one that gave it as `asked`."""
    silent = []
    for broker in brokers:
        try:
            return {**_plan(broker, owner, need), 'asked': broker}
        except OSError as error:      # down, or (404) a build from before this endpoint
            silent.append(f'{broker}: {error}')
    raise ValueError('no broker answered; name one with --broker, or install the fleet list '
                     '(xc-setup scripts/harmony-fleet-brokers-sync.sh). ' + '; '.join(silent))


def _plan(broker, owner, need):
    request = urllib.request.Request(broker.rstrip('/') + '/harmony/gpu/plan',
        data=json.dumps({'owner': owner, 'need': need}).encode(),
        headers={'content-type': 'application/json'}, method='POST')
    try:
        # The mesh is reached directly; a proxy in the environment must not carry it.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=90) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise
        raise ValueError(f'the broker refused the plan ({error.code}): {error.read(2048).decode(errors="replace")}') from error


def _home(path):
    """A shell word for `path` that expands ~/ on the host that runs it."""
    return '"$HOME"/' + shlex.quote(path[2:]) if path.startswith('~/') else shlex.quote(path)


def remote_script(choice, unit, *, owner, vram_gib, workdir, max_seconds, marker, command):
    """The shell text that starts the job on the chosen host. `marker` is printed by the job
    itself, so the caller can tell a refused lease from a program that exited 75."""
    runner = choice['runner']
    inner = 'echo ' + shlex.quote(marker) + ' >&2; exec ' + shlex.join(command)
    lease = [runner['python'], '-m', 'livestack_node.fenced_exclusive_run',
             '--device-id', choice['device'], '--owner', owner, '--min-free-gib', f'{vram_gib:g}',
             '--wait-seconds', f'{CARD_WAIT_S:g}', '--max-seconds', f'{max_seconds:g}',
             '--', '/bin/sh', '-c', inner]
    return ('export XDG_RUNTIME_DIR=/run/user/$(id -u); exec systemd-run --user --quiet --collect --pipe --wait '
            f'--unit={unit} --working-directory={_home(workdir)} '
            f'--setenv=PYTHONPATH={shlex.quote(runner["pythonpath"])} --setenv=PATH="$PATH" '
            f'--setenv=CUDA_VISIBLE_DEVICES={shlex.quote(choice["cuda_visible"])} ' + shlex.join(lease))


def _address(choice, broker):
    return urllib.parse.urlsplit(choice.get('broker') or broker).hostname


def _argv(address, script):
    if address in ('127.0.0.1', 'localhost', '::1'):
        return ['/bin/sh', '-c', script]
    return ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '-o', 'ServerAliveInterval=30',
            address, script]


class KeptInput:
    """This command's standard input, given whole to each attempt.

    The first attempt used to inherit it: ssh read it to the end, the card refused the job, and the
    next card's program got nothing (histo's score generator, 2026-12-30). It is copied to a file as
    it arrives, never read ahead of the start, so an input that never ends still works."""

    def __init__(self, source=0):
        self.source, self.file = source, tempfile.TemporaryFile()
        self.size, self.ended, self.reader = 0, False, None
        self.news = threading.Condition()

    def _read(self):
        try:
            while True:
                data = os.read(self.source, 1 << 16)
                if not data:
                    break
                sent = 0
                while sent < len(data):
                    sent += os.pwrite(self.file.fileno(), data[sent:], self.size + sent)
                with self.news:
                    self.size += len(data)
                    self.news.notify_all()
        except OSError as error:
            # Half an input is not the job that was asked for: stop it, as an interrupt does.
            print(f'the input could not be kept: {error}', file=sys.stderr, flush=True)
            os.kill(os.getpid(), signal.SIGTERM)
            return
        with self.news:
            self.ended = True
            self.news.notify_all()

    def feed(self, child):
        """Write everything to `child`'s input from the beginning, on a thread of its own."""
        if self.reader is None:
            self.reader = threading.Thread(target=self._read, daemon=True)
            self.reader.start()

        def write():
            at = 0
            try:
                while True:
                    with self.news:
                        while at >= self.size and not self.ended and child.poll() is None:
                            self.news.wait(0.5)
                        if at >= self.size:
                            break
                    data = os.pread(self.file.fileno(), 1 << 16, at)
                    child.stdin.write(data)
                    child.stdin.flush()
                    at += len(data)
            except (BrokenPipeError, ValueError):
                pass                            # it ended without reading all of it
            finally:
                try:
                    child.stdin.close()
                except OSError:
                    pass
        threading.Thread(target=write, daemon=True).start()


def attempt(choice, broker, kept=None, **job):
    """(started, status) of one try on one card."""
    unit = 'harmony-gpu-' + uuid.uuid4().hex[:12]
    marker = 'harmony-gpu-started-' + unit
    address = _address(choice, broker)
    return supervise(_argv(address, remote_script(choice, unit, marker=marker, **job)), marker,
                     _argv(address, f'XDG_RUNTIME_DIR=/run/user/$(id -u) systemctl --user stop {unit}'),
                     **({'stdin': subprocess.PIPE, 'kept': kept} if kept else {}))


def supervise(argv, marker, stop_argv, stdin=None, kept=None):
    """(started, status) of a remote unit: `marker` on its stderr means the job itself began; a signal here runs
    `stop_argv`."""
    child = subprocess.Popen(argv, stdin=stdin, stderr=subprocess.PIPE, start_new_session=True)
    if kept:
        kept.feed(child)
    stopping = []

    def stop(number, _frame):
        if not stopping:
            stopping.append(number)
            subprocess.Popen(stop_argv, start_new_session=True)

    old = {s: signal.signal(s, stop) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    started = False
    try:
        for line in child.stderr:
            if line.strip() == marker.encode():
                started = True
                continue
            sys.stderr.buffer.write(line)
            sys.stderr.buffer.flush()
        status = child.wait()
    finally:
        for s, handler in old.items():
            signal.signal(s, handler)
    if stopping:
        raise SystemExit(128 + stopping[0])
    return started, status


def here(command, host, address):
    """A caller's own command, on this machine, told which host was chosen."""
    return subprocess.run(['/bin/sh', '-c', command],
                          env={**os.environ, 'HARMONY_HOST': host, 'HARMONY_ADDRESS': address}).returncode


def run(brokers, owner, need, *, wait_seconds, before=None, after=None, here=here, planner=plan, attempter=attempt,
        sleep=time.sleep, clock=time.monotonic, repeatable=False, **job):
    deadline = clock() + wait_seconds
    tried = set()
    while True:
        answer = planner(brokers, owner, need)
        broker = answer.get('asked')
        fitting = [r for r in answer['ranked'] if r['fits']]
        if not fitting and not any(r.get('waits') for r in answer['ranked']):
            raise ValueError('no card in the fleet can ever take this: ' + '; '.join(
                f"{r['device']}: {r['why_not']}" for r in answer['ranked']))
        choice = next((r for r in fitting if r['device'] not in tried), None)
        if choice is not None:
            print(f"Harmony chose {choice['device']}" + (f", evicting {', '.join(choice['evicts'])}"
                  if choice['evicts'] else ''), file=sys.stderr, flush=True)
            tried.add(choice['device'])
            at = (choice.get('host'), _address(choice, broker)) if before or after else ()
            if before and here(before, *at):
                print(f"the --before command failed for {choice['device']}; asking again", file=sys.stderr, flush=True)
            else:
                started, status = attempter(choice, broker, owner=owner, vram_gib=need['vram_gib'], **job)
                if started and status == DEVICE_LOST and repeatable and clock() < deadline:
                    # Its card is out of service now, so the next plan leaves it out.
                    print(f"{choice['device']} failed under the job; running it again from the start", file=sys.stderr, flush=True)
                    continue
                if started:
                    if status == DEVICE_LOST:
                        print(f"{choice['device']} failed under the job. It was not run again: say --repeatable if that is safe",
                              file=sys.stderr, flush=True)
                    elif status == 255:
                        # ssh's own status. Unreachable is not stopped, so never a second copy.
                        print(f"exit 255: if the connection to {choice.get('host')} was lost, the job may still be running there",
                              file=sys.stderr, flush=True)
                    if after and here(after, *at):
                        print(f'the --after command failed; the program itself ended {status}', file=sys.stderr)
                        return status or 1
                    return status
                print(f"{choice['device']} was not granted (exit {status}); asking again", file=sys.stderr, flush=True)
            if clock() < deadline:
                continue
        if clock() >= deadline:
            print('no card was free in time: ' + '; '.join(
                f"{r['device']}: {r.get('why_not', 'not granted')}" for r in answer['ranked']), file=sys.stderr)
            return REFUSED
        tried.clear()
        sleep(min(REPLAN_S, max(0.0, deadline - clock())))


def default_brokers():
    from .host_run import FLEET_FILE, brokers
    if os.environ.get('HARMONY_GPU_BROKER'):
        return [os.environ['HARMONY_GPU_BROKER']]
    try:
        listed = list(brokers(os.environ.get('LIVESTACK_FLEET_BROKERS_FILE', FLEET_FILE)).values())
    except FileNotFoundError:
        listed = []
    return ['http://127.0.0.1:8799', *listed]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--owner', required=True)
    parser.add_argument('--vram-gib', type=float, required=True)
    parser.add_argument('--ram-gib', type=float)
    parser.add_argument('--disk-gib', type=float)
    parser.add_argument('--cpus', type=float)
    parser.add_argument('--os', default='linux')
    parser.add_argument('--arch')
    parser.add_argument('--path', action='append', default=[], help='must exist on the host; repeatable')
    parser.add_argument('--workdir', default='~/')
    parser.add_argument('--max-seconds', type=float, help='the GPU time asked for; required to run')
    parser.add_argument('--wait-seconds', type=float, default=7200)
    parser.add_argument('--broker', help="ask this one only; default: this machine's, then the fleet list")
    parser.add_argument('--before', metavar='CMD', help='run here once a card is chosen and before it is leased '
                        '(HARMONY_HOST, HARMONY_ADDRESS): copy code, build its environment')
    parser.add_argument('--after', metavar='CMD', help='run here when the program has ended, passed or not: fetch its results')
    parser.add_argument('--repeatable', action='store_true', help='if the card fails under the job, run it again from the '
                        'start on another card: only for a job that may safely run twice')
    parser.add_argument('--plan', action='store_true', help='print the ranking; run nothing')
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    need = {k: v for k, v in dict(vram_gib=args.vram_gib, ram_gib=args.ram_gib, disk_gib=args.disk_gib,
            cpus=args.cpus, os=args.os, arch=args.arch, paths=args.path).items() if v is not None}
    brokers = [args.broker] if args.broker else default_brokers()
    if args.workdir != '~/' and not args.before:      # --before may be what creates it
        need['paths'] = need['paths'] + [args.workdir]
    try:
        if args.plan:
            print(json.dumps(plan(brokers, args.owner, need), indent=2))
            return
        if not command or not args.max_seconds or args.max_seconds <= 0:
            parser.error('a command and --max-seconds are required')
        status = run(brokers, args.owner, need, wait_seconds=args.wait_seconds, before=args.before, after=args.after,
                     repeatable=args.repeatable, kept=None if sys.stdin is None or sys.stdin.isatty() else KeptInput(),
                     workdir=args.workdir, max_seconds=args.max_seconds, command=command)
    except (OSError, ValueError) as exc:
        print(f'Harmony GPU run failed: {exc}', file=sys.stderr)
        status = REFUSED
    raise SystemExit(status)


if __name__ == '__main__':
    main()
