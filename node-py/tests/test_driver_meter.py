"""A CPU control process that speaks for a card reads it through the driver, never opening a
CUDA context there (the harmony-llm driver meter, a hand patch on zz-whitby and zz-leaky since
2026-10-19)."""
import builtins
import hashlib
import subprocess

from livestack_node import meters

UUID = "GPU-539d5052-dd3b-6b8e-82ea-15babac9167b"
DEVICE = "zz-leaky/" + hashlib.sha256(UUID[4:].encode()).hexdigest()[:8]


def smi(monkeypatch, out="24576, 20480\n"):
    calls = []

    def fake(argv, **kw):
        calls.append(argv)
        if isinstance(out, Exception):
            raise out
        return 0, out, ""
    monkeypatch.setattr(meters, "bounded_run", fake)
    return calls


def test_reads_the_named_card_in_bytes(monkeypatch):
    calls = smi(monkeypatch)
    assert meters.nvidia_smi_meter(UUID, DEVICE)() == {
        "capacity": {"vram_bytes": 24576 * 1048576}, "free": {"vram_bytes": 20480 * 1048576}}
    assert calls[0][:3] == ["nvidia-smi", "-i", UUID]


def test_an_id_that_names_another_card_gets_no_number(monkeypatch):
    calls = smi(monkeypatch)
    assert meters.nvidia_smi_meter(UUID, "zz-leaky/deadbeef")() is None
    assert meters.nvidia_smi_meter("not-a-uuid", DEVICE)() is None
    assert calls == []


def test_a_failed_or_unreadable_read_reports_nothing(monkeypatch):
    for out in (subprocess.CalledProcessError(9, "nvidia-smi"), "garbage\n", "100, 200\n", "0, 0\n"):
        smi(monkeypatch, out)
        assert meters.nvidia_smi_meter(UUID, DEVICE)() is None


def test_auto_meter_with_the_uuid_set_never_imports_torch(monkeypatch):
    monkeypatch.setenv("LIVESTACK_NVML_GPU_UUID", UUID)
    smi(monkeypatch)
    real = builtins.__import__

    def guard(name, *a, **k):
        assert name != "torch", "auto_meter imported torch"
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", guard)
    meter = meters.auto_meter(DEVICE)
    assert meter()["free"]["vram_bytes"] == 20480 * 1048576
