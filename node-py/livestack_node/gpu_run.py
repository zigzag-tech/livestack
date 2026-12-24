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
which stops the program and then releases the card. Code and data are the caller's to have
in place: state them with `--path`, and only hosts that have them are considered.
"""
import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

REFUSED = 75          # exclusive_run's exit status when the lease is refused or lost
CARD_WAIT_S = 120.0   # how long one chosen card may take to drain before the fleet is asked again
REPLAN_S = 30.0


def plan(broker, owner, need):
    request = urllib.request.Request(broker.rstrip('/') + '/harmony/gpu/plan',
        data=json.dumps({'owner': owner, 'need': need}).encode(),
        headers={'content-type': 'application/json'}, method='POST')
    try:
        # The mesh is reached directly; a proxy in the environment must not carry it.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=90) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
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


def attempt(choice, broker, **job):
    """(started, status) of one try on one card."""
    unit = 'harmony-gpu-' + uuid.uuid4().hex[:12]
    marker = 'harmony-gpu-started-' + unit
    address = _address(choice, broker)
    return supervise(_argv(address, remote_script(choice, unit, marker=marker, **job)), marker,
                     _argv(address, f'XDG_RUNTIME_DIR=/run/user/$(id -u) systemctl --user stop {unit}'))


def supervise(argv, marker, stop_argv, stdin=None):
    """(started, status) of a remote unit: `marker` on its stderr means the job itself began; a signal here runs
    `stop_argv`."""
    child = subprocess.Popen(argv, stdin=stdin, stderr=subprocess.PIPE, start_new_session=True)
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


def run(broker, owner, need, *, wait_seconds, planner=plan, attempter=attempt, sleep=time.sleep,
        clock=time.monotonic, **job):
    deadline = clock() + wait_seconds
    tried = set()
    while True:
        answer = planner(broker, owner, need)
        fitting = [r for r in answer['ranked'] if r['fits']]
        if not fitting and not any(r.get('waits') for r in answer['ranked']):
            raise ValueError('no card in the fleet can ever take this: ' + '; '.join(
                f"{r['device']}: {r['why_not']}" for r in answer['ranked']))
        choice = next((r for r in fitting if r['device'] not in tried), None)
        if choice is not None:
            print(f"Harmony chose {choice['device']}" + (f", evicting {', '.join(choice['evicts'])}"
                  if choice['evicts'] else ''), file=sys.stderr, flush=True)
            started, status = attempter(choice, broker, owner=owner, vram_gib=need['vram_gib'], **job)
            if started:
                return status
            tried.add(choice['device'])
            print(f"{choice['device']} was not granted (exit {status}); asking again", file=sys.stderr, flush=True)
            if clock() < deadline:
                continue
        if clock() >= deadline:
            print('no card was free in time: ' + '; '.join(
                f"{r['device']}: {r.get('why_not', 'not granted')}" for r in answer['ranked']), file=sys.stderr)
            return REFUSED
        tried.clear()
        sleep(min(REPLAN_S, max(0.0, deadline - clock())))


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
    parser.add_argument('--broker', default=os.environ.get('HARMONY_GPU_BROKER', 'http://127.0.0.1:8799'))
    parser.add_argument('--plan', action='store_true', help='print the ranking; run nothing')
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    need = {k: v for k, v in dict(vram_gib=args.vram_gib, ram_gib=args.ram_gib, disk_gib=args.disk_gib,
            cpus=args.cpus, os=args.os, arch=args.arch, paths=args.path).items() if v is not None}
    if args.workdir != '~/':
        need['paths'] = need['paths'] + [args.workdir]
    try:
        if args.plan:
            print(json.dumps(plan(args.broker, args.owner, need), indent=2))
            return
        if not command or not args.max_seconds or args.max_seconds <= 0:
            parser.error('a command and --max-seconds are required')
        status = run(args.broker, args.owner, need, wait_seconds=args.wait_seconds,
                     workdir=args.workdir, max_seconds=args.max_seconds, command=command)
    except (OSError, ValueError) as exc:
        print(f'Harmony GPU run failed: {exc}', file=sys.stderr)
        status = REFUSED
    raise SystemExit(status)


if __name__ == '__main__':
    main()
