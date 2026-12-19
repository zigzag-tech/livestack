"""Acquire, drain, supervise a local GPU command, and release on exit."""
import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.parse
import uuid

from .client import LeaseLost, _admit, _post
from .heartbeat_renewal import renew

# the host broker's longest wait_s on POST /admit (keep in step with hostd.ADMIT_WAIT_MAX_S)
ADMIT_WAIT_MAX_S = 3600.0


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


def run(command, *, device_id, owner, broker, min_free_bytes,
        wait_seconds=7200, max_seconds=None, heartbeat_seconds=20):
    if not command or heartbeat_seconds <= 0 or heartbeat_seconds >= 60:
        raise ValueError('a command and heartbeat interval under60seconds required')
    request_id = 'exclusive-run-' + uuid.uuid4().hex
    print(f'Waiting for Harmony to drain {device_id}', file=sys.stderr, flush=True)
    child = None
    lease = root = None
    pending = False
    stopped = []
    handlers = {}
    started = time.monotonic()

    def interrupt(number, _frame):
        stopped.append(number)
        if child is None:
            raise AcquisitionCancelled()

    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            handlers[sig] = signal.signal(sig, interrupt)
        pending = True
        grant, authority = _admit('', owner_id=owner, brokers=[broker], exclusive_device=True,
            device_id=device_id, min_free_bytes=min_free_bytes, wait_timeout_s=wait_seconds,
            # wait_seconds also covers waiting in line: without queue_wait_s the broker refuses at once
            # whenever another request (a model load that arrived first, say) is ahead in the device's line.
            # The host broker answers 400 to a wait_s above its ADMIT_WAIT_MAX_S, so cap it there.
            queue_wait_s=min(wait_seconds, ADMIT_WAIT_MAX_S), timeout=2 * wait_seconds + 30,
            request_id=request_id)
        pending = False
        if not grant.get('granted') or grant.get('device_id') != device_id or not grant.get('lease_id'):
            raise LeaseLost(f'exclusive admission refused: {grant}')
        lease = grant['lease_id']
        root = authority + '/lease/' + urllib.parse.quote(lease, safe='')
        # Confirm liveness before allowing the child to initialize CUDA.
        beat, acknowledged_deadline = renew(_post, root + '/heartbeat', None, cancelled=lambda: bool(stopped))
        if beat.get('ok') is not True:
            raise LeaseLost('initial lease heartbeat refused')
        env = os.environ | {'HARMONY_DEVICE_LEASE_ID': lease, 'HARMONY_DEVICE_ID': device_id,
            'HARMONY_LEASE_OWNER': owner, 'HARMONY_BROKER_URL': authority}
        child = subprocess.Popen(command, env=env, start_new_session=True, pass_fds=(9,) if _has_fd9() else ())
        started = time.monotonic()
        print(json.dumps({'state': 'exclusive', 'device_id': device_id, 'lease_id': lease,
                          'child_pid': child.pid}), file=sys.stderr, flush=True)
        next_beat = time.monotonic() + heartbeat_seconds
        while child.poll() is None:
            if stopped:
                return 128 + stopped[0]
            now = time.monotonic()
            if max_seconds is not None and now - started >= max_seconds:
                return 124
            if now >= next_beat:
                beat, acknowledged_deadline = renew(_post, root + '/heartbeat', acknowledged_deadline,
                    cancelled=lambda: bool(stopped))
                if beat.get('ok') is not True:
                    raise LeaseLost('lease heartbeat refused; stopping owned GPU process group')
                next_beat = time.monotonic() + heartbeat_seconds
            time.sleep(.2)
        return child.returncode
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
        # Never release ahead of child cleanup, even on timeout or lease loss.
        if root is not None:
            result = _post(root + '/release', {})
            if result.get('ok') is not True:
                raise LeaseLost('exclusive lease release was not acknowledged')
        elif pending:
            # Durable cancellation also covers cancellation racing server begin.
            _post(broker.rstrip('/') + '/device-requests/' + request_id + '/cancel', {'owner': owner})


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
    parser.add_argument('--max-seconds', type=float)
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ['--'] else args.command
    try:
        status = run(command, device_id=args.device_id, owner=args.owner, broker=args.broker,
            min_free_bytes=int(args.min_free_gib * 2**30), wait_seconds=args.wait_seconds,
            max_seconds=args.max_seconds)
    except (LeaseLost, OSError, ValueError) as exc:
        print(f'Harmony exclusive run failed: {exc}', file=sys.stderr)
        status = 75
    raise SystemExit(status)


if __name__ == '__main__':
    main()
