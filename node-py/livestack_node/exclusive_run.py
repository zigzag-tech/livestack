"""Acquire, drain, supervise a local GPU command, and release on exit."""
import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import uuid

from . import transport
from .client import LeaseLost, _admit, _post
from .heartbeat_renewal import renew

# the host broker's longest wait_s on POST /admit (keep in step with hostd.ADMIT_WAIT_MAX_S)
ADMIT_WAIT_MAX_S = 3600.0
# Exit status when the card failed under the program (75: the lease was refused or lost).
DEVICE_LOST = 76
FAULT_SETTLE_S = 2.0


class AcquisitionCancelled(BaseException):
    pass


def stop_group(child):
    """Stop the owned process group before returning device capacity."""
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass
    # Also cover children left behind after their original parent exited.
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    child.wait()


def share(broker, device_id, owner, vram_bytes):
    """(grant, broker): `vram_bytes` of the card beside what is resident, or a refusal at once."""
    body = json.dumps({'device_id': device_id, 'owner': owner, 'vram_bytes': vram_bytes}).encode()
    # Longer than a heartbeat's: the broker reads every node on the host first. A grant whose
    # answer is lost lapses by itself.
    _status, _headers, raw = transport.dial(broker.rstrip('/'), 'POST', '/yakgrid/gpu/share',
        headers={'Content-Type': 'application/json'}, body=body, timeout=60)
    return json.loads(raw), broker.rstrip('/')


def _share_in_time(broker, device_id, owner, vram_bytes, wait_seconds, held):
    """`share`, asked again while a restart of the broker holds new work back."""
    end, away = time.monotonic() + wait_seconds, False
    while True:
        try:
            grant, authority = share(broker, device_id, owner, vram_bytes)
        except urllib.error.HTTPError:
            raise
        except OSError:
            if not away or time.monotonic() >= end:
                raise
        else:
            if grant.get('held') is not True or time.monotonic() >= end:
                return grant, authority
            away = True
            held(grant)
        time.sleep(min(5.0, max(0.1, end - time.monotonic())))


def run(command, *, device_id, owner, broker, min_free_bytes,
        wait_seconds=7200, max_seconds=None, heartbeat_seconds=20, shared=False):
    if not command or heartbeat_seconds <= 0 or heartbeat_seconds >= 60:
        raise ValueError('a command and heartbeat interval under60seconds required')
    request_id = 'exclusive-run-' + uuid.uuid4().hex
    if not shared:
        print(f'Waiting for YakGrid to drain {device_id}', file=sys.stderr, flush=True)
    claim = {'device_id': device_id, 'owner': owner, 'vram_bytes': min_free_bytes}
    # A broker that restarted takes the claim up again from the heartbeat.
    beat_post = (lambda url, body: _post(url, {**body, 'shared': claim})) if shared else _post
    busy = set()
    child = None
    lease = root = None
    pending = False
    stopped = []
    handlers = {}
    started = time.monotonic()
    fault = {}
    told = set()

    def held(answer):
        """New work is held back for a restart of the broker: said once, then waited out."""
        if answer.get('restart_id') not in told:
            told.add(answer.get('restart_id'))
            print(json.dumps({'state': 'held', **{k: answer.get(k) for k in ('restart_id', 'about_s', 'at_most_s', 'reason')}}),
                  file=sys.stderr, flush=True)

    def heard(answer):
        """The broker fenced this card while the program runs, or would like to restart. Told, not stopped."""
        wanted = answer.get('restart_wanted')
        if isinstance(wanted, dict) and wanted.get('id') not in told:
            told.add(wanted.get('id'))
            print(json.dumps({'state': 'restart-wanted', **wanted}), file=sys.stderr, flush=True)
        if isinstance(answer.get('device_fault'), dict) and not fault:
            fault.update(answer['device_fault'])
            print(json.dumps({'state': 'device-fault', **fault}), file=sys.stderr, flush=True)

    def ended(status):
        """The program's own status, or DEVICE_LOST when its card failed under it."""
        if status and not fault:
            time.sleep(FAULT_SETTLE_S)      # the program often dies before the broker has read why
            try:
                heard(beat_post(root + '/heartbeat', {}))
            except OSError:
                pass
        if not fault:
            # 75 is a check in front of the program that refused the card. A failure beside other
            # work may be theirs (`gpu_run --quiet`), so of a shared run only a success is told.
            if status != 75 and (status == 0 or not shared):
                _tell(authority, {'action': 'outcome', 'part': f'device:{device_id}', 'job': job_name(owner, command), 'ok': status == 0,
                                  'detail': f'exit {status}'})
            return status
        if status == 0 and not fault.get('hard'):
            return 0
        print(json.dumps({'state': 'device-lost', **fault, 'program_exit': status,
                          'note': ('the program ended well, but this card may have given wrong results: recheck them'
                                   if status == 0 else 'the card failed under the program')}), file=sys.stderr, flush=True)
        return DEVICE_LOST

    def interrupt(number, _frame):
        stopped.append(number)
        if child is None:
            raise AcquisitionCancelled()

    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            handlers[sig] = signal.signal(sig, interrupt)
        pending = not shared
        grant, authority = _share_in_time(broker, device_id, owner, min_free_bytes, wait_seconds, held) if shared else _admit('', owner_id=owner, brokers=[broker], exclusive_device=True,
            device_id=device_id, min_free_bytes=min_free_bytes, wait_timeout_s=wait_seconds,
            # wait_seconds also covers waiting in line: without queue_wait_s the broker refuses at once
            # whenever another request (a model load that arrived first, say) is ahead in the device's line.
            # The host broker answers 400 to a wait_s above its ADMIT_WAIT_MAX_S, so cap it there.
            queue_wait_s=min(wait_seconds, ADMIT_WAIT_MAX_S), timeout=2 * wait_seconds + 30,
            request_id=request_id, on_hold=held)
        pending = False
        if not grant.get('granted') or grant.get('device_id') != device_id or not grant.get('lease_id'):
            raise LeaseLost(f"{'shared' if shared else 'exclusive'} admission refused: {grant}")
        lease = grant['lease_id']
        root = authority + '/lease/' + urllib.parse.quote(lease, safe='')
        # Confirm liveness before allowing the child to initialize CUDA.
        beat, acknowledged_deadline = renew(beat_post, root + '/heartbeat', None, cancelled=lambda: bool(stopped))
        busy.update(grant.get('busy') or [])
        if beat.get('ok') is not True:
            raise LeaseLost('initial lease heartbeat refused')
        env = os.environ | {'YAKGRID_DEVICE_LEASE_ID': lease, 'YAKGRID_DEVICE_ID': device_id,
            'YAKGRID_LEASE_OWNER': owner, 'YAKGRID_BROKER_URL': authority}
        child = subprocess.Popen(command, env=env, start_new_session=True, pass_fds=(9,) if _has_fd9() else ())
        started = time.monotonic()
        print(json.dumps({'state': 'shared' if shared else 'exclusive', 'device_id': device_id, 'lease_id': lease,
                          'child_pid': child.pid}), file=sys.stderr, flush=True)
        next_beat = time.monotonic() + heartbeat_seconds
        while child.poll() is None:
            if stopped:
                return 128 + stopped[0]
            now = time.monotonic()
            if max_seconds is not None and now - started >= max_seconds:
                return 124
            if now >= next_beat:
                beat, acknowledged_deadline = renew(beat_post, root + '/heartbeat', acknowledged_deadline,
                    cancelled=lambda: bool(stopped))
                busy.update(beat.get('busy') or [])
                if beat.get('ok') is not True:
                    raise LeaseLost('lease heartbeat refused; stopping owned GPU process group')
                heard(beat)
                next_beat = time.monotonic() + heartbeat_seconds
            time.sleep(.2)
        return ended(child.returncode)
    except InterruptedError:
        if stopped:
            return 128 + stopped[0]
        raise
    except AcquisitionCancelled:
        return 128 + stopped[0]
    finally:
        if child is not None:
            stop_group(child)
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
        if shared and child is not None:
            # What else worked on the card meanwhile: a slow result there says little.
            print(json.dumps({'state': 'shared-ended', 'device_id': device_id, 'beside_busy': sorted(busy)}),
                  file=sys.stderr, flush=True)
        # Never release ahead of child cleanup, even on timeout or lease loss.
        if root is not None:
            result = _post(root + '/release', {})
            if result.get('ok') is not True:
                if not shared:      # a lapsed shared claim holds nothing back
                    raise LeaseLost('exclusive lease release was not acknowledged')
        elif pending:
            # Durable cancellation also covers cancellation racing server begin.
            _post(broker.rstrip('/') + '/device-requests/' + request_id + '/cancel', {'owner': owner})


def job_name(owner, command):
    """The same program with the same arguments is the same job, wherever it runs."""
    # A caller's own start marker is new on each try (`gpu_run.remote_script`).
    text = re.sub(r'yakgrid-gpu-(started|quiet)-\S+', '', '\0'.join(command))
    return f'run:{owner}:' + hashlib.sha256(text.encode()).hexdigest()[:12]


def _tell(broker, body):
    """Best effort: a broker without the endpoint, or none, changes nothing for the program."""
    try:
        _post(broker.rstrip('/') + '/yakgrid/faults', body)
    except Exception:
        pass


def _has_fd9():
    try:
        os.fstat(9)
        return True
    except OSError:
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--device-id', required=True)
    parser.add_argument('--owner', required=True)
    parser.add_argument('--broker', default='http://127.0.0.1:8799')
    parser.add_argument('--min-free-gib', type=float, default=29)
    parser.add_argument('--wait-seconds', type=float, default=7200)
    parser.add_argument('--shared', action='store_true', help='take only --min-free-gib of the card, beside '
                        'what is resident; granted or refused at once')
    parser.add_argument('--max-seconds', type=float)
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    try:
        status = run(command, device_id=args.device_id, owner=args.owner, broker=args.broker,
            min_free_bytes=int(args.min_free_gib * 2**30), wait_seconds=args.wait_seconds,
            max_seconds=args.max_seconds, shared=args.shared)
    except (LeaseLost, OSError, ValueError) as exc:
        print(f'YakGrid exclusive run failed: {exc}', file=sys.stderr)
        status = 75
    raise SystemExit(status)


if __name__ == '__main__':
    main()
