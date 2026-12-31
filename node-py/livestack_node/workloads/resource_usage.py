"""Small cgroup-v2 execution receipt, sampled before the wrapper exits.

The same `sample` also runs in the worker loop (openspec/changes/measured-resource-
declarations): when the kernel kills the unit the wrapper never writes a receipt, and
the cgroup directory is gone by the time systemd reports `failed` (measured, see
node-py/docs/measured-resources.md), so the loop keeps the last good sample.
A figure that could not be read is ABSENT from the result, never zero.
"""
from collections import deque
from pathlib import Path
import os
import re

# CPU is capped by quota, so a cgroup cannot burst for less than one scheduling period, but a
# build still alternates compile bursts with idle link/IO phases: the mean understates what
# placement must leave free. The peak is the busiest window of this length.
CPU_PEAK_WINDOW_SECONDS = 5.0


class CpuPeak:
    """Busiest `window` of cgroup CPU use, in cores, from `cpu.stat usage_usec` readings.
    `peak` stays None (never 0) until one full window has been observed."""

    def __init__(self, window=CPU_PEAK_WINDOW_SECONDS):
        self.window, self.samples, self.peak = window, deque(), None

    def observe(self, now, usage_usec):
        self.samples.append((now, usage_usec))
        # samples[0] is the newest reading at least one window old.
        while len(self.samples) > 1 and now-self.samples[1][0] >= self.window:
            self.samples.popleft()
        then, before = self.samples[0]
        if now-then >= self.window:
            rate = max(0, usage_usec-before)/1e6/(now-then)
            self.peak = rate if self.peak is None else max(self.peak, rate)


def sample(path, workspace=None, baseline=None):
    """Resource figures readable from the attempt cgroup `path` (and the workspace
    filesystem delta when both `workspace` and `baseline` are given)."""
    path = Path(path)
    result = {}
    def values(name):
        try:
            with (path/name).open() as stream:
                text = stream.read(4097)
            if len(text) > 4096:
                return {}
            return {key: int(value) for key, value in (line.split() for line in text.splitlines())}
        except (OSError, ValueError):
            return {}
    for filename, key, label in [('memory.events', 'oom_kill', 'oom_kill'),
                                 ('pids.events', 'max', 'pids_max_events'),
                                 ('cpu.stat', 'usage_usec', 'cpu_usage_usec')]:
        data = values(filename)
        if key in data:
            result[label] = data[key]
    for filename, label in [('memory.peak', 'memory_peak_bytes'), ('pids.peak', 'tasks_peak')]:
        try:
            with (path/filename).open() as stream:
                result[label] = int(stream.read(64))
        except (OSError, ValueError):
            pass
    if workspace is not None and baseline is not None:
        used = filesystem_used(workspace)
        if used is not None:
            result['disk_delta_bytes'] = max(0, used-baseline)
    return result


def filesystem_used(workspace):
    """Bytes in use on the filesystem holding `workspace`, or None. One statvfs call,
    never a tree walk. Other processes can allocate or free space between readings,
    so a volume increase alone does not identify the writer."""
    try:
        stat = os.statvfs(workspace)
    except OSError:
        return None
    return (stat.f_blocks-stat.f_bfree)*stat.f_frsize


def resource_usage(workspace=None, baseline=None):
    group = Path('/proc/self/cgroup').read_text().strip().split('::', 1)[1]
    path = Path('/sys/fs/cgroup')/group.lstrip('/')
    if path.name == 'supervisor':
        path = path.parent
    if not re.fullmatch(r'yakgrid-work-[a-f0-9]{16}-[a-f0-9]{32}\.service', path.name):
        return {}
    result = sample(path, workspace, baseline)
    if 'disk_delta_bytes' in result:
        result['disk_delta_basis'] = 'statvfs'
    return result


def unit_evidence(state):
    """Figures a FAILED systemd unit still carries after its cgroup is gone
    (`Result`, `OOMKills`, `MemoryPeak`, `CPUUsageNSec`). `[not set]` and the
    "infinity" sentinel are absent, never numbers."""
    def number(key):
        value = str(state.get(key, ''))
        if not value.isdigit() or int(value) >= 2**64-1:
            return None
        return int(value)
    result = {}
    kills = number('OOMKills')
    if state.get('Result') == 'oom-kill' or kills:
        result['oom_kill'] = max(kills or 0, 1)
    # Why systemd ended the unit (`timeout` is RuntimeMaxSec, the handler's wall time) and its main exit
    # status: the authority's cause classifier (causes.py) reads them when no receipt exists.
    if state.get('Result') not in (None, '', 'success'):
        result['unit_result'] = str(state['Result'])[:40]
    if str(state.get('ExecMainStatus', '')).isdigit():
        result['exec_main_status'] = int(state['ExecMainStatus'])
    peak, cpu = number('MemoryPeak'), number('CPUUsageNSec')
    if peak is not None:
        result['memory_peak_bytes'] = peak
    if cpu is not None:
        result['cpu_usage_usec'] = cpu//1000
    return result


def merge_evidence(receipt, sampled, unit):
    """One `resources` block with its provenance. A receipt wins and the last loop
    sample fills only what it lacks (`source: receipt`). Without a receipt the unit's
    retained properties and the sample are the evidence (`unit` / `sampled`); with
    neither, `resource_evidence: "none"` is stated and nothing is zero-filled."""
    if receipt is not None:
        merged = dict(receipt)
        for key, value in (sampled or {}).items():
            merged.setdefault(key, value)
        merged['source'] = 'receipt'
        return merged
    merged = dict(sampled or {})
    for key, value in (unit or {}).items():
        merged[key] = (max(merged.get(key, 0), value) if isinstance(value, (int, float))
                       else value)  # text evidence (`unit_result`) has no maximum
    if unit:
        merged['source'] = 'unit'
    elif merged:
        merged['source'] = 'sampled'
    else:
        merged['resource_evidence'] = 'none'
    return merged
