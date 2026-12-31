"""Run a program on a machine that YakGrid chooses from a stated need of RAM and cores.

    python -m livestack_node.host_run --owner histo-films --ram-gib 24 --cpus 8 \\
        --path '~/films/repo' --max-seconds 7200 --workdir '~/films/repo' -- node build.mjs

`gpu_run` for work that needs no GPU. There is no flag for a host: every broker in the fleet
list reports its free RAM, cores, disk and paths, the hosts that fit are tried emptiest
first, and the chosen one is asked again until `--wait-seconds`. On the host the need is a
claim in the machine's RAM ledger, which model loads and workload attempts subtract, and a
ceiling on the program itself (`MemoryMax`, no swap, `CPUQuota`), so it can take what it
asked for and no more. `--plan` prints the ranking and runs nothing.

The program is a transient systemd user unit; interrupting this command, or losing the
connection, stops it. Code and data are the caller's: `--path` limits the choice to hosts
that have them, `--before`/`--after` move what changes once the host is known.
`--reach-back PORT` lends the job one service of the caller's own machine for as long as it runs.
"""
import argparse
import base64
import hashlib
import json
import os
import shlex
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path

from .gpu_need import _host_refusal, validate
from .gpu_run import REFUSED, _argv, _home, here, replan_s, supervise, wait_for_change

FLEET_FILE = '/etc/livestack/fleet-brokers'


def _json(url, payload=None):
    request = urllib.request.Request(url, data=None if payload is None else json.dumps(payload).encode(),
                                     headers={'content-type': 'application/json'})
    # The mesh is reached directly; a proxy in the environment must not carry it.
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=15) as r:
        return json.load(r)


def brokers(path=FLEET_FILE):
    lines = [line.strip() for line in Path(path).read_text().splitlines()]
    return dict(line.split('=', 1) for line in lines if line and not line.startswith('#'))


def rank_hosts(need, reports):
    """Every host, best first. `reports`: host -> (capacity advert, facts) or the error text."""
    out = []
    claimed = {h: why for r in reports.values() if not isinstance(r, str) for h, why in (r[0].get('claimed') or {}).items()}
    for host, report in reports.items():
        row = {'host': host, 'fits': False}
        out.append(row)
        if isinstance(report, str):
            row['why_not'] = report
            continue
        advert, facts = report
        ram = ((advert.get('hosts') or {}).get(host) or {}).get('ram_bytes')
        why = advert.get('out') or claimed.get(host) or _host_refusal(need, ram, facts)
        row['rev'] = advert.get('fault_rev')
        if why:
            row.update(why_not=why, **({'out': True, 'waits': True} if advert.get('out') else {}))
        else:
            row.update(fits=True, ram_gib=round(ram / 2 ** 30, 1), cpus=facts['cpus'], runner=facts['runner'])
    out.sort(key=lambda r: (not r['fits'], -r.get('cpus', 0), -r.get('ram_gib', 0), r['host']))
    return out


def plan(need, fleet, ask=_json):
    reports = {}
    for host, base in fleet.items():
        try:
            reports[host] = (ask(base + '/yakgrid/capacity'), ask(base + '/yakgrid/gpu/facts', {'paths': need['paths']}))
        except (OSError, ValueError) as e:
            reports[host] = f'its broker did not answer: {e}'
    return rank_hosts(need, reports)


def remote_script(choice, unit, attempt, marker, *, owner, need, workdir, max_seconds, command):
    runner = choice['runner']
    hold = base64.b64encode((Path(__file__).parent / 'host_hold.py').read_bytes()).decode()
    inner = [runner['python'], '-c', f"import base64;exec(base64.b64decode('{hold}'))", '--attempt', attempt, '--owner', owner,
             '--ram-gib', f"{need['ram_gib']:g}", '--cpus', f"{need['cpus']:g}", '--max-seconds', f'{max_seconds:g}',
             '--marker', marker, '--', *command]
    return ('export XDG_RUNTIME_DIR=/run/user/$(id -u); exec systemd-run --user --quiet --collect --pipe --wait '
            f"--unit={unit} --working-directory={_home(workdir)} --property=MemoryMax={int(need['ram_gib'] * 2 ** 30)} "
            f"--property=MemorySwapMax=0 --property=CPUQuota={int(need['cpus'] * 100)}% --property=CPUWeight=30 "
            f'--setenv=PYTHONPATH={shlex.quote(runner["pythonpath"])} --setenv=PATH="$PATH" ' + shlex.join(inner))


def attempt(choice, base, *, reach_back=(), **job):
    """(started, status) of one try on one host."""
    key = uuid.uuid4().hex
    # The name workload attempts use, so every reader measures this one's memory the same way (hostview.ATTEMPT_UNIT).
    unit = f"yakgrid-work-{hashlib.sha256(b'host-run').hexdigest()[:16]}-{key}"
    marker = 'yakgrid-host-started-' + key
    address = urllib.request.urlparse(base).hostname
    argv = _argv(address, remote_script(choice, unit, key, marker, **job))
    if argv[0] == 'ssh':
        argv[1:1] = [word for port in reach_back for word in ('-R', f'127.0.0.1:{port}:127.0.0.1:{port}')]
    return supervise(argv, marker,
                     _argv(address, f'XDG_RUNTIME_DIR=/run/user/$(id -u) systemctl --user stop {unit}'), stdin=subprocess.PIPE)


def _here(command, host, base):
    return here(command, host, urllib.request.urlparse(base).hostname)


def run(need, fleet, *, before=None, after=None, here=_here, wait_seconds, planner=plan, attempter=attempt, sleep=time.sleep, clock=time.monotonic, **job):
    deadline = clock() + wait_seconds
    while True:
        ranked = planner(need, fleet)
        for choice in (r for r in ranked if r['fits']):
            print(f"YakGrid chose {choice['host']}", file=sys.stderr, flush=True)
            if before and here(before, choice['host'], fleet[choice['host']]):
                choice['why_not'] = 'the --before command failed'
                continue
            started, status = attempter(choice, fleet[choice['host']], need=need, **job)
            if started:
                if after and here(after, choice['host'], fleet[choice['host']]):
                    print(f"the --after command failed; the program itself ended {status}", file=sys.stderr)
                    return status or 1
                return status
            choice['why_not'] = f'not granted (exit {status})'
        if clock() >= deadline:
            print('no host had room in time: ' + '; '.join(f"{r['host']}: {r['why_not']}" for r in ranked), file=sys.stderr)
            return REFUSED
        # Of the brokers that can say when something changes, that of a host which is out, else any.
        news = next((r for r in sorted(ranked, key=lambda r: not r.get('out')) if r.get('rev') is not None), None)
        wait_for_change({'asked': news and fleet.get(news['host']), 'rev': news and news['rev']},
                        min(replan_s(ranked), max(0.0, deadline - clock())), sleep)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--owner', required=True)
    p.add_argument('--ram-gib', type=float, required=True, help='claimed and enforced')
    p.add_argument('--cpus', type=float, required=True, help='claimed and enforced')
    p.add_argument('--disk-gib', type=float)
    p.add_argument('--os', default='linux')
    p.add_argument('--arch')
    p.add_argument('--path', action='append', default=[], help='must exist on the host; repeatable')
    p.add_argument('--workdir', default='~/')
    p.add_argument('--max-seconds', type=float, help='required to run')
    p.add_argument('--wait-seconds', type=float, default=7200)
    p.add_argument('--fleet', default=os.environ.get('LIVESTACK_FLEET_BROKERS_FILE', FLEET_FILE))
    p.add_argument('--before', metavar='CMD', help='run here once a host is chosen (YAKGRID_HOST, YAKGRID_ADDRESS): bring it up to date')
    p.add_argument('--after', metavar='CMD', help='run here when the program has ended, passed or not: fetch its results')
    p.add_argument('--reach-back', type=int, action='append', default=[], metavar='PORT',
                   help="a port on this machine's 127.0.0.1 the job reaches at the same address; repeatable")
    p.add_argument('--plan', action='store_true', help='print the ranking; run nothing')
    p.add_argument('command', nargs=argparse.REMAINDER)
    a = p.parse_args()
    command = a.command[1:] if a.command[:1] == ['--'] else a.command
    need = {k: v for k, v in dict(ram_gib=a.ram_gib, cpus=a.cpus, disk_gib=a.disk_gib, os=a.os, arch=a.arch,
            paths=a.path + ([a.workdir] if a.workdir != '~/' else [])).items() if v is not None}
    try:
        need, fleet = validate(need, gpu=False), brokers(a.fleet)
        if a.plan:
            print(json.dumps(plan(need, fleet), indent=2))
            return
        if not command or not a.max_seconds or a.max_seconds <= 0:
            p.error('a command and --max-seconds are required')
        status = run(need, fleet, wait_seconds=a.wait_seconds, owner=a.owner, workdir=a.workdir,
                     max_seconds=a.max_seconds, command=command, reach_back=a.reach_back,
                     before=a.before, after=a.after)
    except (OSError, ValueError) as e:
        print(f'YakGrid host run failed: {e}', file=sys.stderr)
        status = REFUSED
    raise SystemExit(status)


if __name__ == '__main__':
    main()
