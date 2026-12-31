"""macOS CPU admission measures busy cores, not loadavg."""
import os
import sys
import time

import pytest

from livestack_node.workloads import darwin_proc


def test_busy_share_first_sample_and_counter_wrap(monkeypatch):
    # The uint32 wrap takes weeks of uptime to occur on a real host.
    samples = iter([(100, 100, 2**32-50, 0), (150, 125, 175, 0), (150, 125, 175, 0)])
    monkeypatch.setattr(darwin_proc, 'cpu_ticks', lambda: next(samples))
    load = darwin_proc.CpuLoad()
    assert load.sample(12) is None
    assert load.sample(12) == pytest.approx(12*75/300)
    assert load.sample(12) is None


@pytest.mark.skipif(sys.platform != 'darwin', reason='real host_statistics')
def test_real_host_counters_move_and_stay_within_the_cores():
    load, cpus = darwin_proc.CpuLoad(), os.cpu_count()
    assert load.sample(cpus) is None
    end = time.monotonic()+1
    while time.monotonic() < end:
        pass
    assert 0.5 < load.sample(cpus) <= cpus
