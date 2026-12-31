"""Run a program on a GPU that YakGrid chooses from a stated need.

    python -m livestack_node.gpu_run --owner histo-shapes --vram-gib 22 --ram-gib 16 \\
        --disk-gib 50 --path '~/histo/.cache/unified/r11' --max-seconds 36000 \\
        --workdir '~/histo' -- .venv-serve/bin/python -u training/...

There is no flag for a host or a card. The broker ranks the fleet (`POST /yakgrid/gpu/plan`),
the program starts on the chosen host under `fenced_exclusive_run` (same lease, heartbeat,
drain and warm fence), and if that card is taken first the fleet is asked again until
`--wait-seconds`. `--plan` prints the ranking and runs nothing.

`--share` is for a small program that can sit beside a resident model: it takes `--vram-gib`
of a card and leaves the rest in use, an idle card first. Nothing is evicted and no card is held
while it waits. A host on an older release still gives it a whole card.

`--capability NAME --proof CMD` asks for a card that was seen to do something, where a path only
says a program is installed. A card without a result yet runs CMD first, under the same lease;
one that fails is passed over (`capabilities`). `--proof-of` names the programs it depends on.

`--share --quiet` is for a program whose result depends on speed: playback, latency, a benchmark.
The driver's per-process figures say how much the OTHER programs on the card compute (`quiet_card`, sent along with
the job). A card that is busy already is given back before the program starts. A neighbour that stays above
`--quiet-limit` for `--quiet-patience` seconds stops the program, which starts again on another card; the disturbing
card is left alone for a while, and a whole card is asked for last. `--passed-if CMD` judges the program's output here;
without it exit status 0 is a pass. A pass is kept however busy the neighbours were. A failure is kept only from a quiet
card (or the last, whole one), so it is the program's own. Standard output is held back until the run that counts has
ended. The last line on stderr is the verdict:

    {"state": "quiet-verdict", "verdict": "quiet" | "disturbed" | "unknown" | "not-run", ...}

"unknown" means the driver did not say whose load it was. Quiet is observed, not guaranteed.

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
import base64
import json
import os
import shlex
import signal
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from pathlib import Path

REFUSED = 75          # exclusive_run's exit status when the lease is refused or lost
DEVICE_LOST = 76      # and when the card failed under the program
CARD_WAIT_S = 120.0   # how long one chosen card may take to drain before the fleet is asked again
REPLAN_S = 30.0
OUT_REPLAN_S = 10.0
QUIET_LIMIT = 20.0    # percent of the card its neighbours may compute
QUIET_PATIENCE_S = 20.0
QUIET_BEFORE_S = 5.0
QUIET_TRIES = 3       # disturbed runs before only a whole card will do
AVOID_S = 600.0       # a card that disturbed a run
AVOID_BUSY_S = 120.0  # a card that was busy when looked at: looking again is cheap


def plan(brokers, owner, need, **asks):
    """The first answer among `brokers`, with the one that gave it as `asked`."""
    silent = []
    for broker in brokers:
        try:
            answer = _plan(broker, owner, need, asks)
            if asks.get('capability') and answer.get('capability') != asks['capability']:
                raise OSError('its release does not know capabilities')
            return {**answer, 'asked': broker}
        except OSError as error:      # down, or (404) a build from before this endpoint
            silent.append(f'{broker}: {error}')
    raise ValueError('no broker answered; name one with --broker, or install the fleet list '
                     '(xc-setup scripts/yakgrid-fleet-brokers-sync.sh). ' + '; '.join(silent))


def wait_for_change(answer, seconds, sleep=time.sleep):
    """Until the broker that made this plan hears that a card went out or came back, or `seconds`."""
    if answer.get('rev') is None or not answer.get('asked'):      # an older broker
        return sleep(seconds)
    began = time.monotonic()
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"{answer['asked'].rstrip('/')}/yakgrid/faults/wait?rev={answer['rev']}&timeout={seconds:g}",
                         timeout=seconds + 10) as response:
            json.load(response)
    except (OSError, ValueError):
        sleep(max(0.0, seconds - (time.monotonic() - began)))


def replan_s(ranked):
    """A card that is out and comes back by itself is asked about more often: the news of it can be lost."""
    return OUT_REPLAN_S if any(r.get('out') and r.get('waits') for r in ranked) else REPLAN_S


def silent_hosts(answer):
    """Hosts that may take the job once they answer again: down or restarting, not on an old build."""
    return sorted(g['host'] for g in answer.get('unreachable') or [] if g.get('gap') in ('unreachable', 'out-of-service'))


def _plan(broker, owner, need, asks):
    request = urllib.request.Request(broker.rstrip('/') + '/yakgrid/gpu/plan',
        data=json.dumps({'owner': owner, 'need': need, **{k: v for k, v in asks.items() if v}}).encode(),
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


def remote_script(choice, unit, *, owner, vram_gib, workdir, max_seconds, marker, command, proof=None, quiet=None):
    """The shell text that starts the job on the chosen host. `marker` is printed by the job
    itself, so the caller can tell a refused lease from a program that exited 75. `quiet` has the limit, the
    patience and whether to stop; the monitor's source goes along, since the host's release may not have it."""
    runner = choice['runner']
    inner = ''
    if quiet:
        source = base64.b64encode(zlib.compress((Path(__file__).parent / 'quiet_card.py').read_bytes(), 9)).decode()
        watch = [runner['python'], '-c', f'import base64,zlib;exec(zlib.decompress(base64.b64decode("{source}")))', '--tag', quiet_tag(marker),
                 '--limit', f"{quiet['limit']:g}"]
        if quiet['stop']:       # a whole card has no neighbours to look for
            inner += shlex.join([*watch, '--before', f'{QUIET_BEFORE_S:g}']) + f' || exit {REFUSED}; '
        command = [*watch, '--patience', f"{quiet['patience']:g}", *([] if quiet['stop'] else ['--no-stop']), '--', *command]
        max_seconds += QUIET_BEFORE_S
    if proof and choice.get('prove'):       # refused before the marker: the next card is tried
        inner = shlex.join([runner['python'], '-m', 'livestack_node.capabilities',
                            *(w for p in proof['of'] for w in ('--of', p)), proof['capability'], '--', '/bin/sh', '-c', proof['command']]
                           ) + f' || exit {REFUSED}; '
    inner += 'echo ' + shlex.quote(marker) + ' >&2; exec ' + shlex.join(command)
    lease = [runner['python'], '-m', 'livestack_node.fenced_exclusive_run',
             '--device-id', choice['device'], '--owner', owner, '--min-free-gib', f'{vram_gib:g}',
             '--wait-seconds', f'{CARD_WAIT_S:g}', '--max-seconds', f'{max_seconds:g}',
             *(['--shared'] if choice.get('share') else []), '--', '/bin/sh', '-c', inner]
    return ('export XDG_RUNTIME_DIR=/run/user/$(id -u); exec systemd-run --user --quiet --collect --pipe --wait '
            f'--unit={unit} --working-directory={_home(workdir)} '
            f'--setenv=PYTHONPATH={shlex.quote(runner["pythonpath"])} --setenv=PATH="$PATH" '
            f'--setenv=CUDA_VISIBLE_DEVICES={shlex.quote(choice["cuda_visible"])} ' + shlex.join(lease))


def quiet_tag(marker):
    return marker.replace('started', 'quiet')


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


def attempt(choice, broker, *, stdout=None, report=None, kept=None, **job):
    """(started, status) of one try on one card. `report` is filled with what the monitor said, under a `quiet` job."""
    unit = 'yakgrid-gpu-' + uuid.uuid4().hex[:12]
    marker = 'yakgrid-gpu-started-' + unit
    address = _address(choice, broker)
    stop = _argv(address, f'XDG_RUNTIME_DIR=/run/user/$(id -u) systemctl --user stop {unit}')
    said = None
    if report is not None:
        tag = quiet_tag(marker).encode() + b' '

        def said(line):
            own, found, told = line.partition(tag)      # the program may have left its last line open
            if found:
                report.update(json.loads(told))
                sys.stderr.buffer.write(own + b'\n' if own else b'')
                return True
            if line.startswith(b'{"state": "shared-ended"'):
                report['models'] = json.loads(line)['beside_busy']
    started, status = supervise(_argv(address, remote_script(choice, unit, marker=marker, **job)), marker, stop,
                                stdout=stdout, said=said, **({'stdin': subprocess.PIPE, 'kept': kept} if kept else {}))
    if report is not None and started and 'exit' not in report:
        subprocess.run(stop, stderr=subprocess.DEVNULL)      # a lost connection: never run it twice at once
    return started, status


def supervise(argv, marker, stop_argv, stdin=None, stdout=None, said=None, kept=None):
    """(started, status) of a remote unit: `marker` on its stderr means the job itself began; a signal here runs
    `stop_argv`. `said` sees each other line first and keeps it from being shown by returning true."""
    child = subprocess.Popen(argv, stdin=stdin, stdout=stdout, stderr=subprocess.PIPE, start_new_session=True)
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
            if said and said(line):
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
                          env={**os.environ, 'YAKGRID_HOST': host, 'YAKGRID_ADDRESS': address}).returncode


def run(brokers, owner, need, *, wait_seconds, before=None, after=None, here=here, planner=plan, attempter=attempt,
        sleep=time.sleep, clock=time.monotonic, repeatable=False, **job):
    deadline = clock() + wait_seconds
    tried = set()
    while True:
        answer = planner(brokers, owner, need)
        broker = answer.get('asked')
        fitting = [r for r in answer['ranked'] if r['fits']]
        if not fitting and not any(r.get('waits') for r in answer['ranked']):
            why = '; '.join(f"{r['device']}: {r['why_not']}" for r in answer['ranked'])
            if not silent_hosts(answer):
                raise ValueError('no card in the fleet can ever take this: ' + why)
            print(f"no card that answers can take this ({why}); waiting for {', '.join(silent_hosts(answer))}", file=sys.stderr, flush=True)
        choice = next((r for r in fitting if r['device'] not in tried), None)
        if choice is not None:
            print(f"YakGrid chose {choice['device']}" + (f", evicting {', '.join(choice['evicts'])}"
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
        wait_for_change(answer, min(replan_s(answer['ranked']), max(0.0, deadline - clock())), sleep)


def run_quiet(brokers, owner, need, *, quiet, passed_if=None, wait_seconds, before=None, after=None, here=here, planner=plan,
              attempter=attempt, judge=None, out=None, sleep=time.sleep, clock=time.monotonic, **job):
    """`run` for a program whose result counts only when its neighbours were quiet. `planner` takes `share`."""
    judge, out = judge or judged, out or sys.stdout.buffer
    begun, deadline = clock(), clock() + wait_seconds
    avoid, attempts, seen, disturbed, kept, why = {}, [], set(), 0, None, ''

    def end(status, verdict, **more):
        out.flush()
        print(json.dumps({'state': 'quiet-verdict', 'verdict': verdict, 'status': status, **more, 'attempts': attempts}),
              file=sys.stderr, flush=True)
        return status

    def give(kept):
        status, verdict, more, output = kept
        output.seek(0)
        shutil.copyfileobj(output, out)
        return end(status, verdict, **more)

    while True:
        # A shared place is free in minutes and a whole card may not be in an hour, so that is asked for last.
        modes = [True] * (disturbed < QUIET_TRIES) + [False] * (disturbed >= QUIET_TRIES or clock() >= begun + wait_seconds / 2)
        choice = None
        for share in modes:
            answer = planner(brokers, owner, need, share=share)
            fitting = [r for r in answer['ranked'] if r['fits']]
            if not fitting and not any(r.get('waits') for r in answer['ranked']) and not silent_hosts(answer):
                raise ValueError('no card in the fleet can ever take this: ' + '; '.join(
                    f"{r['device']}: {r['why_not']}" for r in answer['ranked']))
            why = '; '.join(f"{r['device']}: {r.get('why_not', 'not quiet or not granted')}" for r in answer['ranked'])
            choice = next((r for r in fitting if bool(r.get('share')) == share and (r['device'], share) not in seen
                           and not (share and avoid.get(r['device'], 0) > clock())), None)
            if choice:
                break
        if choice is None:
            if clock() >= deadline:
                print('no quiet card was free in time: ' + why, file=sys.stderr)
                return give(kept) if kept else end(REFUSED, 'disturbed' if disturbed else 'not-run', stopped=bool(disturbed))
            seen.clear()
            wait_for_change(answer, min(replan_s(answer['ranked']), max(0.0, deadline - clock())), sleep)
            continue
        device = choice['device']
        seen.add((device, share))
        print(f'YakGrid chose {device}, ' + ('shared' if share else 'whole') + (f", evicting {', '.join(choice['evicts'])}"
              if choice['evicts'] else ''), file=sys.stderr, flush=True)
        at = (choice.get('host'), _address(choice, answer.get('asked'))) if before or after else ()
        if before and here(before, *at):
            print(f'the --before command failed for {device}; asking again', file=sys.stderr, flush=True)
            continue
        report, output = {}, tempfile.TemporaryFile()
        started, status = attempter(choice, answer.get('asked'), owner=owner, vram_gib=need['vram_gib'], stdout=output,
                                    report=report, quiet={**quiet, 'stop': share}, **job)
        if not started:
            busy = report.get('verdict') == 'busy'
            if busy:
                avoid[device] = clock() + AVOID_BUSY_S
                attempts.append({'device': device, 'verdict': 'busy', 'neighbours_mean': report['neighbours_mean'],
                                 'neighbours': report['neighbours']})
            print(f'{device} ' + (f"is busy ({report['neighbours_mean']:g}% used by {', '.join(report['neighbours'])})" if busy
                  else f'was not granted (exit {status})') + '; asking again', file=sys.stderr, flush=True)
            continue
        if status == DEVICE_LOST and clock() < deadline:
            # A quiet run may be repeated by its own contract, and the plan now leaves this card out.
            attempts.append({'device': device, 'verdict': 'device-lost', 'whole': not share, 'status': status})
            print(f'{device} failed under the job; running it again elsewhere', file=sys.stderr, flush=True)
            continue
        if 'exit' not in report:        # the monitor was cut off, and what it said before the start is not about the run
            report = {'verdict': 'unknown', 'models': report.get('models', [])}
        verdict = report.pop('verdict')
        facts = {'device': device, 'whole': not share, **report}
        attempts.append({'device': device, 'verdict': verdict, 'whole': not share, 'status': status,
                         'neighbours_worst': report.get('neighbours_worst'), 'stopped': report.get('stopped', False)})
        if not report.get('stopped'):
            if after and here(after, *at):
                print(f'the --after command failed; the program itself ended {status}', file=sys.stderr)
                status = status or 1
            passed = status == 0 and judge(passed_if, output)
            kept = (status, verdict, {'passed': passed, **facts}, output)
            if passed or verdict == 'quiet' or not share:
                return give(kept)
        disturbed += 1
        avoid[device] = clock() + AVOID_S
        print(f"{device}: " + ('stopped' if report.get('stopped') else 'failed') + f' beside {", ".join(report.get("neighbours") or ["unknown load"])}'
              f" (verdict {verdict}, neighbours up to {report.get('neighbours_worst')}%); trying another card", file=sys.stderr, flush=True)


def judged(command, output):
    """Whether the program's output passes `command`, run on this machine."""
    if not command:
        return True
    output.seek(0)
    return subprocess.run(['/bin/sh', '-c', command], stdin=output, stdout=subprocess.DEVNULL).returncode == 0


def default_brokers():
    from .host_run import FLEET_FILE, brokers
    if os.environ.get('YAKGRID_GPU_BROKER'):
        return [os.environ['YAKGRID_GPU_BROKER']]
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
    parser.add_argument('--share', action='store_true', help='take only --vram-gib of a card, beside a resident model')
    parser.add_argument('--quiet', action='store_true', help='with --share: only a run whose neighbours compute little counts')
    parser.add_argument('--quiet-limit', type=float, default=QUIET_LIMIT, metavar='PERCENT',
                        help='how much of the card its neighbours may compute (default %(default)g)')
    parser.add_argument('--quiet-patience', type=float, default=QUIET_PATIENCE_S, metavar='SECONDS',
                        help='how long they may exceed it before the program is stopped (default %(default)g)')
    parser.add_argument('--passed-if', metavar='CMD', help='with --quiet: run here with the program\'s output on stdin; '
                        '0 when it passes')
    parser.add_argument('--capability', metavar='NAME', help='only a card seen to do this; needs --proof')
    parser.add_argument('--proof', metavar='CMD', help='shell command: 0 when the leased card can do it (90 s at most)')
    parser.add_argument('--proof-of', metavar='PATH', action='append', default=[],
                        help='a program the proof depends on, there or not; a change voids the result; repeatable')
    parser.add_argument('--workdir', default='~/')
    parser.add_argument('--max-seconds', type=float, help='the GPU time asked for; required to run')
    parser.add_argument('--wait-seconds', type=float, default=7200)
    parser.add_argument('--broker', help="ask this one only; default: this machine's, then the fleet list")
    parser.add_argument('--before', metavar='CMD', help='run here once a card is chosen and before it is leased '
                        '(YAKGRID_HOST, YAKGRID_ADDRESS): copy code, build its environment')
    parser.add_argument('--after', metavar='CMD', help='run here when the program has ended, passed or not: fetch its results')
    parser.add_argument('--repeatable', action='store_true', help='if the card fails under the job, run it again from the '
                        'start on another card: only for a job that may safely run twice')
    parser.add_argument('--plan', action='store_true', help='print the ranking; run nothing')
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    need = {k: v for k, v in dict(vram_gib=args.vram_gib, ram_gib=args.ram_gib, disk_gib=args.disk_gib,
            cpus=args.cpus, os=args.os, arch=args.arch, paths=args.path).items() if v is not None}
    if bool(args.capability) != bool(args.proof):
        parser.error('--capability and --proof go together')
    if args.quiet and not args.share or args.passed_if and not args.quiet:
        parser.error('--quiet goes with --share, and --passed-if with --quiet')
    if not 0 < args.quiet_limit <= 100 or args.quiet_patience < 5:
        parser.error('--quiet-limit is a percentage and --quiet-patience at least 5 s')
    proof = {'capability': args.capability, 'command': args.proof, 'of': args.proof_of} if args.proof else None
    brokers = [args.broker] if args.broker else default_brokers()
    if args.workdir != '~/' and not args.before:      # --before may be what creates it
        need['paths'] = need['paths'] + [args.workdir]
    try:
        if args.plan:
            print(json.dumps(plan(brokers, args.owner, need, share=args.share, capability=args.capability), indent=2))
            return
        if not command or not args.max_seconds or args.max_seconds <= 0:
            parser.error('a command and --max-seconds are required')
        job = dict(wait_seconds=args.wait_seconds, before=args.before, after=args.after, proof=proof,
                   kept=None if sys.stdin is None or sys.stdin.isatty() else KeptInput(),
                   workdir=args.workdir, max_seconds=args.max_seconds, command=command)
        if args.quiet:
            status = run_quiet(brokers, args.owner, need, passed_if=args.passed_if,
                               quiet={'limit': args.quiet_limit, 'patience': args.quiet_patience},
                               planner=lambda *asked, share: plan(*asked, share=share, capability=args.capability), **job)
        else:
            status = run(brokers, args.owner, need, repeatable=args.repeatable, planner=lambda *asked: plan(
                *asked, share=args.share, capability=args.capability), **job)
    except (OSError, ValueError) as exc:
        print(f'YakGrid GPU run failed: {exc}', file=sys.stderr)
        if args.quiet:
            print(json.dumps({'state': 'quiet-verdict', 'verdict': 'not-run', 'status': REFUSED}), file=sys.stderr)
        status = REFUSED
    raise SystemExit(status)


if __name__ == '__main__':
    main()
