"""Conservative review of a disputed Linux statvfs reading after attempt stop."""
import math
import os
import re
import stat
import time

# Only a completed native workspace can be examined. This never runs in
# admission, the sampling loop or authority reads. Include the inputs and
# supervisor files, and count hard links separately, to overstate the bound.
MAX_ENTRIES = 2048
MAX_DEPTH = 16
BUDGET_SECONDS = 0.075


class Inconclusive(Exception):
    pass


def _footprint(root, limit):
    deadline = time.monotonic() + BUDGET_SECONDS
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY | os.O_CLOEXEC
    count = total = 0

    def account(info):
        nonlocal count, total
        count += 1
        if count > MAX_ENTRIES or time.monotonic() >= deadline:
            raise Inconclusive('inspection_budget')
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise Inconclusive('unsupported_entry')
        total += max(info.st_size, info.st_blocks * 512)
        if total >= limit:
            raise Inconclusive('at_or_above_limit')

    def visit(directory, depth):
        if depth > MAX_DEPTH:
            raise Inconclusive('inspection_depth')
        before = os.fstat(directory)
        with os.scandir(directory) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                if info.st_dev != before.st_dev:
                    raise Inconclusive('different_device')
                account(info)
                if stat.S_ISDIR(info.st_mode):
                    child = os.open(entry.name, flags, dir_fd=directory)
                    try:
                        if not os.path.samestat(info, os.fstat(child)):
                            raise Inconclusive('directory_changed')
                        visit(child, depth + 1)
                    finally:
                        os.close(child)
        if before.st_ctime_ns != os.fstat(directory).st_ctime_ns:
            raise Inconclusive('directory_changed')

    fd = os.open(root, flags)
    try:
        initial = os.fstat(fd)
        account(initial)
        visit(fd, 0)
        if not os.path.samestat(initial, root.lstat()):
            raise Inconclusive('directory_changed')
        if time.monotonic() >= deadline:
            raise Inconclusive('inspection_budget')
        return total
    finally:
        os.close(fd)


def disputed_volume(assignment, result):
    if not isinstance(result, dict) or type(result.get('exit_code')) is not int or result['exit_code'] != 0:
        return False
    if assignment.get('environment') is not None:
        return False
    data = result.get('resources')
    if not isinstance(data, dict) or data.get('disk_delta_basis') != 'statvfs':
        return False
    if data.get('resource_evidence') == 'none' or any(
            type(data.get(k)) is not int or data[k] != 0 for k in ('pids_max_events', 'oom_kill')):
        return False
    need = (assignment.get('spec') or {}).get('need') or {}
    declared = need.get('disk_bytes')
    return (type(declared) in (int, float) and 0 < declared < math.inf
            and type(data.get('disk_delta_bytes')) is int and data['disk_delta_bytes'] >= declared)


def review_stopped_workspace(workspace, assignment, result):
    """Only called for a disputed receipt once the native unit is stopped."""
    attempt = assignment['attempt_id']
    if not re.fullmatch('[0-9a-f]{32}', attempt):
        raise ValueError('unexpected workspace identity')
    data = dict(result['resources'])
    try:
        retained = _footprint(workspace/attempt, assignment['spec']['need']['disk_bytes'])
    except Inconclusive as error:
        data['disk_review'] = str(error)
    except OSError:
        data['disk_review'] = 'inspection_unavailable'
    else:
        # Preserve the original observation. The entire retained directory
        # is an upper bound on its net growth, not a count of bytes written.
        data['filesystem_delta_bytes'] = data.pop('disk_delta_bytes')
        data.pop('disk_delta_basis')
        data['workspace_footprint_bytes'] = retained
        data['disk_review'] = 'below_limit'
    return dict(result, resources=data)
