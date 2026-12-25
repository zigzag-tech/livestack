"""A unit with no engine process is reported `stopped`, which the broker believes
at once (hostbroker `authoritative_absent`). xc-tower-ubuntu 2026-12-02: after this
node's idle sweep the broker still remembered flash_next resident and granted it
onto a card an image worker had since filled."""
import importlib.util
import json
import socket
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1] / "examples" / "harmony-llm" / "server.py"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    import os
    units = tmp_path_factory.mktemp("units") / "units.json"
    units.write_text(json.dumps([
        {"name": "llm_a", "model": "m/a", "port": _free_port(), "footprint_gb": 21,
         "attributes": {"class": "llm", "params_b": 27}},
    ]))
    os.environ["HARMONY_LLM_UNITS_FILE"] = str(units)
    spec = importlib.util.spec_from_file_location("harmony_llm_server_stopped", HERE)
    module = importlib.util.module_from_spec(spec)
    sys.modules["harmony_llm_server_stopped"] = module
    try:
        spec.loader.exec_module(module)
    except Exception as e:                      # vLLM/torch absent in CI
        pytest.skip(f"harmony-llm server not importable here: {e}")
    return module


class _Proc:
    def __init__(self, alive):
        self.alive = alive

    def poll(self):
        return None if self.alive else 0


def test_no_process_and_nothing_listening_is_stopped(srv):
    srv._procs.pop("llm_a", None)
    assert srv._stopped("llm_a") is True
    assert srv._UNITS["llm_a"].extra_report()["stopped"] is True


def test_a_live_process_is_not_stopped(srv):
    srv._procs["llm_a"] = _Proc(alive=True)
    try:
        assert srv._stopped("llm_a") is False
    finally:
        srv._procs.pop("llm_a", None)


def test_an_engine_listening_on_its_port_is_not_stopped(srv):
    # Adopted across a restart: not our process, but up.
    with socket.socket() as s:
        s.bind(("127.0.0.1", srv.SPECS["llm_a"]["port"]))
        s.listen(1)
        assert srv._stopped("llm_a") is False
