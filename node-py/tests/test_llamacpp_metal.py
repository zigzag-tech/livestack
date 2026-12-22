"""Boundary cases for a broker-owned, single-GPU Metal child.

A real Metal process verifies the OS readings. Separate cases force missing
startup evidence, corrupted counters and Linux compatibility on CI.
"""
import os
import sys

import pytest

from engines import llamacpp
from engines.llamacpp import LlamaCppEngine

SPEC = {"name": "trial", "engine": "llamacpp", "port": 19193,
        "llamacpp_bin": "/private/llama-server", "gguf": "/models/first.gguf",
        "max_model_len": "8192", "footprint_gb": 25, "ram_gb": 25,
        "extra_args": "--device MTL0 --jinja --kv-unified",
        "attributes": {"trial": True, "max_concurrent": 2}}


def test_metal_argv_and_guard(monkeypatch):
    monkeypatch.setattr(llamacpp, "DARWIN", True, raising=False)
    engine = LlamaCppEngine()
    args = engine.argv(SPEC)
    assert args[0] == SPEC["llamacpp_bin"]
    assert args[args.index("--host") + 1] == "127.0.0.1"
    assert args[args.index("-c") + 1] == "8192"
    assert args[args.index("--device") + 1] == "MTL0"
    for extras in ["", "--device CUDA0", "--device MTL0 --device none",
                   "--device MTL0 --host 0.0.0.0", "--device MTL0 -ngl 0"]:
        with pytest.raises(ValueError, match="Metal"):
            engine.argv({**SPEC, "extra_args": extras})
    maximum = llamacpp.max_unbroken_chars(SPEC)
    assert 128 < maximum <= (512 << 10) // 640
    assert engine.request_refusal(SPEC, "chat/completions", {"text": "a" * maximum}) is None
    assert engine.request_refusal(SPEC, "chat/completions", {"text": "a" * (maximum + 1)})


def test_capture_retains_only_placement_counters():
    engine = LlamaCppEngine()
    capture = engine.capture()
    for _ in range(20_000):
        capture.feed("unrelated server message\n")
    assert not capture.lines
    assert not capture.placed
    capture.feed("loading model on Metal\n")
    capture.feed("load_tensors: offloaded 0/42 layers to GPU\n")
    assert not capture.placed
    capture.feed("load_tensors: offloaded 42/42 layers to GPU\n")
    assert not capture.placed
    capture.feed("load_tensors: MTL0 model buffer size = 123.45 MiB\n")
    assert capture.placed
    assert not capture.lines


def test_metal_cost_requires_actual_child_evidence(monkeypatch):
    monkeypatch.setattr(llamacpp, "DARWIN", True, raising=False)
    engine = LlamaCppEngine()
    cap = engine.capture()
    assert engine.measure(SPEC, cap, None, [])["measured"] == "unknown"
    from engines import metal
    monkeypatch.setattr(metal, "process_memory", lambda pid: (1300, 1700))
    assert engine.measure(SPEC, cap, 123, [])["measured"] == "unknown"
    cap.feed("ggml_metal_device_init: GPU name: Apple M4 Max")
    cap.feed("load_tensors: offloaded 42/42 layers to GPU")
    row = engine.measure(SPEC, cap, 123, [])
    assert row["footprint"] == 1700
    assert row["ram_resident_bytes"] == 1300
    assert row["unified"] is True
    monkeypatch.setattr(metal, "process_memory", lambda pid: None)
    assert engine.measure(SPEC, cap, 123, [])["measured"] == "unknown"


def test_metal_launch_requires_matching_grant_and_measured_memory(monkeypatch):
    from engines import NoRoom
    from livestack_node import meters
    monkeypatch.setattr(llamacpp, "DARWIN", True)
    engine = LlamaCppEngine()
    dev = "mac/mlx0"
    host = {}
    monkeypatch.setattr(meters, "host_mem", lambda ttl_s: host)
    with pytest.raises(NoRoom, match="unmeasured"):
        engine.check_placement(SPEC, dev, dev)
    host["available_bytes"] = 24 << 30
    with pytest.raises(NoRoom, match="below"):
        engine.check_placement(SPEC, dev, dev)
    host["available_bytes"] = 26 << 30
    for grant in [None, "", "other/mlx0", "mac/gpu0"]:
        with pytest.raises(NoRoom, match="grant"):
            engine.check_placement(SPEC, dev, grant)
    with pytest.raises(NoRoom, match="RAM"):
        engine.check_placement({**SPEC, "ram_gb": 1}, dev, dev)
    engine.check_placement(SPEC, dev, dev)
    with pytest.raises(RuntimeError, match="unverified"):
        engine.check_measurement(SPEC, {"measured": "unknown"})
    with pytest.raises(RuntimeError, match="exceeded"):
        engine.check_measurement(SPEC, {"measured": "llamacpp-metal", "footprint": 26 << 30})
    engine.check_measurement(SPEC, {"measured": "llamacpp-metal", "footprint": 25 << 30})


def test_native_host_page_bounds_and_unknown():
    from livestack_node.darwin_memory import page_bytes
    assert page_bytes(200, 300, 16384, 16 << 30) == 500 * 16384
    assert page_bytes(0, 0, 16384, 16 << 30) == 0
    assert page_bytes(2**32 - 1, 0, 16384, 16 << 30) is None
    assert page_bytes(45, 1, -1, 16 << 30) is None


@pytest.mark.skipif(sys.platform != "darwin", reason="native Mach accounting")
def test_native_host_and_child_are_measured_without_psutil(monkeypatch):
    from livestack_node.darwin_memory import process_memory
    from livestack_node.meters import _read_host_mem
    monkeypatch.setitem(sys.modules, "psutil", None)
    for _ in range(3):
        host = _read_host_mem()
        assert 0 < host["available_bytes"] <= host["total_bytes"]
        rss, peak = process_memory(os.getpid())
        assert 0 < rss < host["total_bytes"] and 0 < peak < host["total_bytes"]
    assert process_memory(-1) is None
