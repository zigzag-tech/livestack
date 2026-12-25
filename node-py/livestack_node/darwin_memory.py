"""Native measurements for macOS nodes, without forking an MLX process.

Mach host statistics and libproc are fixed-size interfaces. A failed probe
is represented by a missing reading. Never substitute the installed RAM.
"""
from __future__ import annotations

import ctypes as c
import os
import sys


def page_bytes(free: int, inactive: int, size: int, total: int) -> int | None:
    # vm_statistics64.free_count already includes speculative pages.
    if size <= 0 or total <= 0 or free < 0 or inactive < 0:
        return None
    available = (free + inactive) * size
    return available if available <= total else None


def available_memory(total: int) -> int | None:
    """As on psutil's Darwin host, count free and inactive pages once."""
    if sys.platform != "darwin" or total <= 0:
        return None
    try:
        lib = c.CDLL("/usr/lib/libSystem.B.dylib")
        port = c.c_uint32
        lib.mach_task_self.restype = port
        lib.mach_host_self.restype = port
        lib.mach_port_deallocate.argtypes = [port, port]
        lib.host_statistics64.argtypes = [port, c.c_int, c.c_void_p, c.POINTER(c.c_uint32)]
        # vm_statistics64 starts with four natural_t page counters. Reserve
        # aligned space for newer revisions. The count is in integer_t units.
        storage = (c.c_uint64 * 64)()
        count = c.c_uint32(c.sizeof(storage) // c.sizeof(c.c_int32))
        task = lib.mach_task_self()
        host = lib.mach_host_self()
        if not host:
            return None
        try:
            status = lib.host_statistics64(host, 4, c.byref(storage), c.byref(count))
        finally:
            released = lib.mach_port_deallocate(task, host)
        if released or status or count.value < 4:
            return None
        pages = c.cast(storage, c.POINTER(c.c_uint32))
        return page_bytes(pages[0], pages[2], os.sysconf("SC_PAGE_SIZE"), total)
    except (AttributeError, ValueError, OSError):
        return None


class _UsageV4(c.Structure):
    # sys/resource.h rusage_info_v4 (16-byte UUID, 35 uint64_t counters).
    _fields_ = [("uuid", c.c_uint8 * 16), ("before_rss", c.c_uint64 * 6),
                ("rss", c.c_uint64), ("physical", c.c_uint64),
                ("before_max", c.c_uint64 * 20), ("peak", c.c_uint64),
                ("tail", c.c_uint64 * 6)]


def process_memory(pid: int) -> tuple[int, int] | None:
    """Report the resident set and peak physical charge of the owned PID."""
    if sys.platform != "darwin" or not 0 < pid < 2**31:
        return None
    try:
        lib = c.CDLL("/usr/lib/libSystem.B.dylib")
        lib.proc_pid_rusage.argtypes = [c.c_int, c.c_int, c.c_void_p]
        usage = _UsageV4()
        if lib.proc_pid_rusage(pid, 4, c.byref(usage)) != 0:
            return None
        if not usage.rss or not usage.physical or usage.peak < usage.physical:
            return None
        return usage.rss, usage.peak
    except (AttributeError, OSError):
        return None
