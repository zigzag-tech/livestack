"""Evidence for an owned llama.cpp process on Apple unified memory."""
from __future__ import annotations

import math
import re

from livestack_node.darwin_memory import process_memory
from . import LineCapture, NoRoom


class PlacementCapture(LineCapture):
    """The output pipe remains live during requests. Never retain raw lines."""
    _offloaded = re.compile(r"\boffloaded (\d{1,5})/(\d{1,5}) layers to GPU\b")
    _metal = re.compile(
        r"^ggml_metal_(?:device_)?init:.*(?:GPU name|device name):\s*Apple\b|"
        r"^load_tensors:.*\b(?:MTL0|Metal(?:_Mapped)?)\s+model buffer size\s*=|"
        r"^(?:llama_model_load_from_file_impl|llama_model_load):.*\busing device MTL0\b")

    def __init__(self):
        super().__init__()
        self.device = False
        self.full = False

    @property
    def placed(self):
        return self.device and self.full

    def feed(self, line: str):
        if self.placed:
            return
        sample = line[:512]
        if self._metal.search(sample):
            self.device = True
        if sample.startswith("load_tensors:"):
            match = self._offloaded.search(sample)
            if match:
                self.full = int(match[1]) == int(match[2]) > 0


def validate_tokens(tokens):
    # The broker places the single unified device. Never permit an override
    # of the device, offload count, child address or the advertised slots.
    forbidden = {"--host", "--port", "-ngl", "--gpu-layers", "--n-gpu-layers",
                 "-np", "--parallel", "-c", "--ctx-size", "-dev", "--fit", "-fit"}
    if tokens.count("--device") != 1 or any(
            t.split("=", 1)[0] in forbidden or t.startswith("--device=") for t in tokens):
        raise ValueError("Metal requires one explicit device and fixed launch bounds")
    pos = tokens.index("--device")
    if tokens[pos + 1:pos + 2] != ["MTL0"]:
        raise ValueError("Metal placement requires --device MTL0")


def require_placement(spec, expected, device, host):
    if not expected.endswith("/mlx0") or device != expected:
        raise NoRoom("Metal requires a broker grant for the local unified device")
    amount = float(spec.get("ram_gb", 0))
    prior = float(spec.get("footprint_gb", 0))
    if not (math.isfinite(amount) and math.isfinite(prior) and amount >= prior > 0):
        raise NoRoom("Metal requires a host RAM declaration covering its working set")
    available = (host or {}).get("available_bytes")
    if not isinstance(available, int):
        raise NoRoom("Metal host memory unmeasured")
    if available < amount * (1 << 30):
        raise NoRoom("Metal host memory below the admitted working set")


def measure(capture, pid):
    def missing(reason):
        return {"measured": "unknown", "source": "llamacpp-metal", "unmatched": [reason]}

    if not getattr(capture, "placed", False):
        return missing("Metal offload unconfirmed")
    cost = process_memory(pid) if pid else None
    if cost is None:
        return missing("Metal process memory unavailable")
    rss, peak = cost
    # Metal buffers and mapped weights may also contribute to the resident
    # set. Never charge the same pages twice as separate CPU and GPU memory.
    working_set = max(rss, peak)
    return {"measured": "llamacpp-metal", "source": "proc_pid_rusage_v4",
            "unified": True, "footprint": working_set, "min_footprint": working_set,
            "ram_resident_bytes": rss, "peak_physical_bytes": peak, "unmatched": []}
