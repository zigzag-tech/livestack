"""meters.py — best-effort live device-memory meters for the /residence snapshot.

A meter is a zero-arg callable returning::

    {"capacity": {"vram_bytes": <int>}, "free": {"vram_bytes": <int>}}

read off the REAL device, or ``None`` on any failure (the broker then falls back to
its configured budget). This is what lets the YakGrid planner reconcile against
*measured* free memory instead of trusting static footprint bookkeeping — robust to
non-fleet processes, footprint drift, and (on Metal) unified-memory pressure.

Meters never raise: a node must keep serving even if memory introspection breaks.
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import time
from typing import Callable, Dict, Optional, Tuple

_STUCK: Dict[tuple, subprocess.Popen] = {}


def bounded_run(argv, timeout: float) -> Tuple[Optional[int], str, str]:
    """(exit status, stdout, stderr), or (None, "", why) when it did not end in ``timeout``.

    ``subprocess.run(timeout=)`` kills the child and then waits for it. A child stuck inside a
    failed GPU driver cannot be killed (zz-dragon, 2026-12-30), so that wait never ends and takes
    its caller with it. Here the child is left behind, and the same command is not started again
    until it has gone, so a stuck driver collects one process and not one per probe."""
    import tempfile
    key = tuple(argv)
    old = _STUCK.get(key)
    if old is not None:
        if old.poll() is None:
            return None, "", f"an earlier {argv[0]} is still stuck in the driver"
        _STUCK.pop(key, None)
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True)
        end = time.monotonic() + timeout
        while child.poll() is None:
            if time.monotonic() >= end:
                child.kill()
                try:
                    child.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    _STUCK[key] = child
                return None, "", f"{argv[0]} did not answer in {timeout:g} s"
            time.sleep(0.02)
        out.seek(0)
        err.seek(0)
        return child.returncode, out.read(1 << 20).decode(errors="replace"), err.read(1 << 16).decode(errors="replace")


def nvidia_smi_meter(gpu_uuid: str, device_id: Optional[str] = None) -> Callable[[], Optional[dict]]:
    """Free/total of one card read from the driver with ``nvidia-smi``, without creating a
    CUDA context in this process.

    For a control process that runs on the CPU but speaks for a card (yakgrid-llm, whose
    engine is a separate vLLM or llama.cpp process): every torch reading of free memory
    opens a context on the card, a few hundred MB of the memory it was asked to measure.
    The card is named by its physical UUID (``LIVESTACK_NVML_GPU_UUID``), and the reading
    is used only when ``device_id``'s suffix is that UUID's hashed id (as
    ``resolve_device_id`` derives it): an id that names another card gets no number. A
    failed read reports nothing; it never falls back to torch. Ran on zz-whitby and
    zz-leaky as a hand patch from 2026-10-19 until it landed here."""
    valid = bool(re.fullmatch(r"GPU-[0-9a-fA-F-]{36}", gpu_uuid or ""))
    suffix = (device_id or "").rsplit("/", 1)[-1]
    matches = valid and suffix == hashlib.sha256(gpu_uuid[4:].encode()).hexdigest()[:8]

    def meter() -> Optional[dict]:
        if not matches:
            return None
        try:
            _status, raw, _err = bounded_run(
                ["nvidia-smi", "-i", gpu_uuid, "--query-gpu=memory.total,memory.free",
                 "--format=csv,noheader,nounits"], timeout=3)
            total, free = (int(v) for v in raw.strip().split(","))
            if total <= 0 or not 0 <= free <= total:
                return None
            return {"capacity": {"vram_bytes": total * 1048576},
                    "free": {"vram_bytes": free * 1048576}}
        except Exception:
            return None
    return meter


def cuda_meter(device: Optional[int] = None) -> Callable[[], Optional[dict]]:
    """Driver-level free/total via ``torch.cuda.mem_get_info`` — counts ALL processes
    on the GPU, not just this one, so it sees contention the fleet didn't declare.

    ``device=None`` means **the device this process is actually using**, resolved
    at read time via ``torch.cuda.current_device()``. It used to default to 0,
    which is right only on a single-GPU host. Measured on node-a
    (2x RTX 3090, one polyasr pinned to each card): both nodes reported the
    identical pressure, because both metered card 0. Two engines reporting the
    same number cannot break a tie between themselves, so the load signal was
    present, plausible, and useless — the failure mode that looks like working
    software.

    Pass an explicit index to meter a device other than the current one."""
    def meter() -> Optional[dict]:
        try:
            import torch
            if not torch.cuda.is_available():
                return None
            dev = torch.cuda.current_device() if device is None else device
            free, total = torch.cuda.mem_get_info(dev)
            return {"capacity": {"vram_bytes": int(total)},
                    "free": {"vram_bytes": int(free)}}
        except Exception:
            return None
    return meter


def cuda_self_meter(device: int = 0) -> Callable[[], Optional[dict]]:
    """What THIS process is holding on the GPU, split into live tensors vs the
    allocator's reserved-but-unused pool.

    `cuda_meter` above answers "how full is the card"; it cannot answer "who is
    holding it, and is any of it reclaimable". That gap produced a real outage:
    a TTS node reported every unit `resident: false` — YakGrid had evicted them —
    while the process still held 14.7 GB, because PyTorch's caching allocator
    keeps freed blocks in its reserved pool. Declared state said "nothing
    resident", the driver said "full", and the planner had no lever, because you
    cannot evict what is already evicted. ASR on the same card then failed every
    request with `CUDA out of memory. Tried to allocate 2.00 MiB`.

    `reserved - allocated` was called the reclaimable pool, and it is NOT one.
    `empty_cache()` releases a SEGMENT, and only a segment with no live block in
    it — so unused bytes sharing a segment with a live block are not reclaimable
    by any lever this process has. Measured 2026-09-08: a node reported 3.4 GB
    "reclaimable" of which `empty_cache()` returned zero, because 9.6 MB of
    cuBLAS workspace sat in the two segments that held it all. The broker asked
    it to reclaim 265 times and believed the number each time.

    So the split is three ways, and `reclaimable` now means what its name says:

    * `allocated_bytes`   — live blocks.
    * `fragmented_bytes`  — free bytes stuck in segments that hold a live block
      (`inactive_split`). Not returnable until whatever pins the segment goes.
    * `reclaimable_bytes` — free bytes in wholly-free segments: what
      `empty_cache()` would actually hand back.
    """
    def meter() -> Optional[dict]:
        try:
            import torch
            if not torch.cuda.is_available():
                return None
            if not torch.cuda.is_initialized():
                # Nothing held, and reading the allocator would create the context it reports.
                return {"allocated_bytes": 0, "reserved_bytes": 0, "fragmented_bytes": 0,
                        "reclaimable_bytes": 0}
            reserved = int(torch.cuda.memory_reserved(device))
            allocated = int(torch.cuda.memory_allocated(device))
            stats = torch.cuda.memory_stats(device) or {}
            fragmented = int(stats.get("inactive_split_bytes.all.current", 0))
            return {
                "allocated_bytes": allocated,
                "reserved_bytes": reserved,
                "fragmented_bytes": fragmented,
                # Never negative: the three readings are sampled from a live
                # allocator and can disagree by a block between calls.
                "reclaimable_bytes": max(0, reserved - allocated - fragmented),
            }
        except Exception:
            return None
    return meter


def leak_signal(self_usage: Optional[dict], resident_footprint_bytes: int,
                slack_bytes: int = 1_500_000_000) -> Optional[dict]:
    """Is this process holding materially more VRAM than its resident units explain?

    Returns None when the reading is unavailable or within `slack_bytes` (kernels,
    activation, fragmentation all cost real memory that no footprint declares).
    Otherwise it names the gap — which is the signal that was missing when a node
    sat on 14.7 GB with nothing resident.

    It is deliberately a SIGNAL, not an action. Calling `empty_cache()` from a
    monitoring path would fight the allocator on the hot path; the point is that
    the condition becomes visible — in `/residence`, in the broker's snapshot —
    an hour after it starts rather than after a neighbouring service dies.
    """
    if not self_usage:
        return None
    reserved = int(self_usage.get("reserved_bytes", 0))
    unexplained = reserved - resident_footprint_bytes
    if unexplained <= slack_bytes:
        return None
    return {
        "unexplained_bytes": int(unexplained),
        "reserved_bytes": reserved,
        "resident_footprint_bytes": int(resident_footprint_bytes),
        "reclaimable_bytes": int(self_usage.get("reclaimable_bytes", 0)),
        "fragmented_bytes": int(self_usage.get("fragmented_bytes", 0)),
        "hint": ("this process holds VRAM its resident units do not explain; "
                 "an evicted model whose allocator pool was never returned looks "
                 "exactly like this. `reclaimable` is what a reclaim would return "
                 "now; `fragmented` is stuck behind a live block in the same "
                 "segment and needs whatever pins it to go first"),
    }


def mlx_meter() -> Callable[[], Optional[dict]]:
    """Apple unified-memory view via MLX. ``capacity`` = the GPU working-set budget
    Apple recommends; ``free`` = budget minus live MLX allocations. Reclaimable cache
    is NOT counted as used (MLX frees it on demand), matching real allocatability."""
    def meter() -> Optional[dict]:
        try:
            import mlx.core as mx
            try:
                info = mx.device_info()
            except Exception:
                info = mx.metal.device_info()
            total = int(info.get("max_recommended_working_set_size")
                        or info.get("memory_size") or 0)
            if total <= 0:
                return None
            try:
                active = int(mx.get_active_memory())
            except Exception:
                active = int(mx.metal.get_active_memory())
            free = max(0, total - active)
            # `unified` is not decoration: on Apple silicon these bytes ARE the
            # host's RAM, so a reader that adds device capacity to host capacity
            # reports a machine with twice the memory it has. The device is the
            # only thing that knows; saying so here is cheaper than every
            # consumer guessing from a device id that starts with "mlx".
            return {"capacity": {"vram_bytes": total},
                    "free": {"vram_bytes": free},
                    "unified": True}
        except Exception:
            return None
    return meter


def device_matches_process(device_id: Optional[str]) -> Optional[bool]:
    """Does ``device_id`` name the device this process is actually on?

    Three answers, and the third is the important one:

    * ``True``  — proven the same device.
    * ``False`` — proven a DIFFERENT device. The node's identity and its meter
      disagree, so any number the meter produces is about somebody else's card.
    * ``None``  — cannot tell. An operator-supplied id like ``"qwen-sg"`` says
      nothing about a CUDA ordinal, and refusing on that would silently disable a
      working meter across a whole fleet. Unverifiable is not the same as wrong.

    Only the suffix after the last ``/`` is examined, because the host part is a
    name and names are exactly what 0.3 stopped trusting.
    """
    if not device_id:
        return None
    suffix = device_id.rsplit("/", 1)[-1]
    try:
        import torch
        if not torch.cuda.is_available():
            return None
        current = torch.cuda.current_device()
        if suffix.startswith("gpu") and suffix[3:].isdigit():
            return int(suffix[3:]) == current
        if len(suffix) == 8 and all(c in "0123456789abcdef" for c in suffix):
            import hashlib
            uuid = getattr(torch.cuda.get_device_properties(current), "uuid", None)
            if uuid is None:
                return None
            return hashlib.sha256(str(uuid).encode()).hexdigest()[:8] == suffix
    except Exception:
        return None
    return None


def refusing_meter() -> Callable[[], Optional[dict]]:
    """A meter that reports nothing. `pressure` then falls to *no opinion*
    rather than to a confident wrong number, which is the whole distinction the
    `load` contract rests on."""
    return lambda: None


def auto_meter(device_id: Optional[str] = None,
               log: Callable[[str], None] = print) -> Optional[Callable[[], Optional[dict]]]:
    """Pick a meter by what's importable + available on this node: CUDA (torch) first,
    else MLX. ``None`` if neither — the broker falls back to the configured budget.

    ``device_id`` is the node's resolved identity (see
    :func:`livestack_node.facade.resolve_device_id`). When it can be PROVEN to
    name a different device than this process is on, the meter refuses: it
    reports nothing and says so once. Three separate bugs on 2026-09-05 had one
    root — two nodes on different cards reporting byte-identical pressure — and
    the shape of that failure is a plausible number, not an error. A meter that
    is measuring the wrong card is worse than no meter, because a consumer reads
    silence as "no opinion" and a wrong number as fact.

    ``LIVESTACK_NVML_GPU_UUID`` set means a control process that must not open a context:
    the meter is :func:`nvidia_smi_meter` and torch is never imported.
    """
    uuid = (os.environ.get("LIVESTACK_NVML_GPU_UUID") or "").strip()
    if uuid:
        return nvidia_smi_meter(uuid, device_id)
    try:
        import torch
        if torch.cuda.is_available():
            if device_matches_process(device_id) is False:
                try:
                    on = torch.cuda.current_device()
                except Exception:
                    on = "?"
                log(f"[livestack] meter refused: process is on cuda:{on}, "
                    f"meter would read {device_id}")
                return refusing_meter()
            return cuda_meter()
    except Exception:
        pass
    try:
        import mlx.core  # noqa: F401
        return mlx_meter()
    except Exception:
        pass
    return None


class PeakMeter:
    """This-PROCESS allocation high-water since the last ``reset()``. Distinct from
    the device meters above (which read device-wide *free*): a peak meter reads the
    allocator's continuously-maintained max, so a millisecond activation spike is
    captured even when sampled only every second. Used to MEASURE a unit's peak
    activation for the planner's ``activation_headroom``. ``peak_bytes()`` -> int or
    None; never raises."""
    def peak_bytes(self) -> Optional[int]: ...   # pragma: no cover
    def reset(self) -> None: ...                 # pragma: no cover


def cuda_peak_meter() -> PeakMeter:
    class _CudaPeak(PeakMeter):
        def peak_bytes(self) -> Optional[int]:
            try:
                import torch
                if not torch.cuda.is_available():
                    return None
                return int(torch.cuda.max_memory_allocated())
            except Exception:
                return None

        def reset(self) -> None:
            try:
                import torch
                if torch.cuda.is_available():
                    torch.cuda.reset_peak_memory_stats()
            except Exception:
                pass
    return _CudaPeak()


def mlx_peak_meter() -> PeakMeter:
    class _MlxPeak(PeakMeter):
        def peak_bytes(self) -> Optional[int]:
            try:
                import mlx.core as mx
                try:
                    return int(mx.get_peak_memory())
                except Exception:
                    return int(mx.metal.get_peak_memory())
            except Exception:
                return None

        def reset(self) -> None:
            try:
                import mlx.core as mx
                try:
                    mx.reset_peak_memory()
                except Exception:
                    mx.metal.reset_peak_memory()
            except Exception:
                pass
    return _MlxPeak()


def auto_peak_meter() -> Optional[PeakMeter]:
    """Pick a per-process peak meter by backend (CUDA first, else MLX). ``None`` if
    neither — the node then reports no measured activation headroom."""
    try:
        import torch
        if torch.cuda.is_available():
            return cuda_peak_meter()
    except Exception:
        pass
    try:
        import mlx.core  # noqa: F401
        return mlx_peak_meter()
    except Exception:
        pass
    return None


def host_ram_meter() -> Callable[[], Optional[dict]]:
    """The meter for a node whose device IS the host CPU (``attach(backend="cpu")``).

    Same shape as the card meters, so the planner and the fleet view need no
    special case: capacity is system RAM, free is what the kernel says is
    available. The key stays ``vram_bytes`` because that is the planner's one
    memory dimension, and a ``{machine}/cpu`` device id is what says the bytes
    are host RAM. ``None`` when RAM cannot be read, like every other meter.
    """
    def meter() -> Optional[dict]:
        mem = host_mem()
        if not mem or not mem.get("total_bytes") or mem.get("available_bytes") is None:
            return None
        return {"capacity": {"vram_bytes": int(mem["total_bytes"])},
                "free": {"vram_bytes": int(mem["available_bytes"])}}
    return meter


# -- host RAM ---------------------------------------------------------------
#
# VRAM is what YakGrid arbitrates; it is not all a node OCCUPIES. An ASR server
# holds decoded audio and feature buffers in host RAM, an LLM wrapper holds a
# tokenizer and page tables, and a CPU-only node (a build host) holds nothing on
# a card at all — so a view built from `device_mem` alone shows a machine as
# empty while it is swapping. The one number that answers "what else is on this
# machine" is system RAM, and until now no node reported it.
#
# stdlib only, by the same rule as the rest of this file: a meter must not add a
# dependency to every model server in the fleet. psutil is used when the process
# already has it (exact, and one call) and never required.

_HOST_MEM_MEMO = {"at": 0.0, "value": None}


def host_mem(ttl_s: float = 2.0) -> Optional[dict]:
    """System RAM on this host, and what THIS process holds of it.

        {"total_bytes": ..., "available_bytes": ..., "process_rss_bytes": ...}

    Memoised because this is read on every `/residence` — a broker with a dozen
    peers and a dashboard behind it must not repeat system probes per poll. The
    macOS fallback deliberately uses in-process Mach APIs: forking `vm_stat` or
    `ps` from a multithreaded MLX process can deadlock a concurrent model load.

    Never raises, and reports partial truth rather than none: a host whose
    `available` cannot be read still reports its total and this process's RSS,
    which is more than the nothing that a single failed probe used to cost.
    """
    import time as _time
    now = _time.monotonic()
    if _HOST_MEM_MEMO["value"] is not None and now - _HOST_MEM_MEMO["at"] < ttl_s:
        return _HOST_MEM_MEMO["value"]
    out = _read_host_mem()
    _HOST_MEM_MEMO.update(at=now, value=out)
    return out


def _read_host_mem() -> Optional[dict]:
    out: dict = {}
    try:
        import psutil                      # exact where it is already installed
        vm = psutil.virtual_memory()
        out["total_bytes"] = int(vm.total)
        out["available_bytes"] = int(vm.available)
        out["process_rss_bytes"] = int(psutil.Process().memory_info().rss)
        return out
    except Exception:
        pass
    import os
    import sys
    try:
        out["total_bytes"] = int(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"))
    except Exception:
        pass
    if sys.platform == "win32":
        try:
            from .workloads.windows_proc import memory_status
            memory = memory_status()
            out["total_bytes"] = int(memory["total"])
            out["available_bytes"] = int(memory["available"])
        except Exception:
            pass
    elif sys.platform.startswith("linux"):
        try:
            with open("/proc/meminfo") as fh:
                for line in fh:
                    if line.startswith("MemAvailable:"):
                        out["available_bytes"] = int(line.split()[1]) * 1024
                    elif line.startswith("MemTotal:"):
                        out["total_bytes"] = int(line.split()[1]) * 1024
        except Exception:
            pass
        try:
            with open("/proc/self/statm") as fh:
                pages = int(fh.read().split()[1])
            out["process_rss_bytes"] = pages * os.sysconf("SC_PAGE_SIZE")
        except Exception:
            pass
    elif sys.platform == "darwin":
        from .darwin_memory import available_memory
        available = available_memory(out.get("total_bytes", 0))
        if available is not None:
            out["available_bytes"] = available
        try:
            import ctypes

            class _TimeValue(ctypes.Structure):
                _fields_ = [("seconds", ctypes.c_int32),
                            ("microseconds", ctypes.c_int32)]

            class _MachTaskBasicInfo(ctypes.Structure):
                _fields_ = [("virtual_size", ctypes.c_uint64),
                            ("resident_size", ctypes.c_uint64),
                            ("resident_size_max", ctypes.c_uint64),
                            ("user_time", _TimeValue),
                            ("system_time", _TimeValue),
                            ("policy", ctypes.c_int32),
                            ("suspend_count", ctypes.c_int32)]

            lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            lib.mach_task_self.restype = ctypes.c_uint32
            lib.task_info.argtypes = [ctypes.c_uint32, ctypes.c_int,
                                      ctypes.c_void_p,
                                      ctypes.POINTER(ctypes.c_uint32)]
            info = _MachTaskBasicInfo()
            count = ctypes.c_uint32(ctypes.sizeof(info) // ctypes.sizeof(ctypes.c_int32))
            # MACH_TASK_BASIC_INFO = 20. KERN_SUCCESS = 0.
            if lib.task_info(lib.mach_task_self(), 20, ctypes.byref(info),
                             ctypes.byref(count)) == 0:
                out["process_rss_bytes"] = int(info.resident_size)
        except Exception:
            pass
    return out or None
