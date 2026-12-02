"""A unit's template spelling of "no thinking" (engines.model_dialect)."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "examples", "harmony-llm"))
from engines import model_dialect  # noqa: E402

INKLING = {"name": "inkling_mini", "engine": "llamacpp",
           "thinking_off": {"chat_template_kwargs": {"reasoning_effort": "none"}, "thinking_budget_tokens": 1024}}


def _body(**kw):
    return json.dumps({"messages": [{"role": "user", "content": "hi"}], **kw}).encode()


def test_thinking_off_is_spelled_the_way_the_template_reads_it():
    out = json.loads(model_dialect(INKLING, "chat/completions", _body(chat_template_kwargs={"enable_thinking": False})))
    assert out["chat_template_kwargs"] == {"reasoning_effort": "none", "enable_thinking": False}
    assert out["thinking_budget_tokens"] == 1024


def test_a_kwarg_the_caller_set_wins():
    out = json.loads(model_dialect(INKLING, "chat/completions",
                                   _body(chat_template_kwargs={"enable_thinking": False, "reasoning_effort": "low"},
                                         thinking_budget_tokens=4096)))
    assert out["chat_template_kwargs"]["reasoning_effort"] == "low"
    assert out["thinking_budget_tokens"] == 4096


def test_anything_else_passes_byte_for_byte():
    for body in (_body(), _body(chat_template_kwargs={"enable_thinking": True}), b"not json"):
        assert model_dialect(INKLING, "chat/completions", body) == body
    asked = _body(chat_template_kwargs={"enable_thinking": False})
    assert model_dialect({"name": "qwen"}, "chat/completions", asked) == asked
    assert model_dialect(INKLING, "embeddings", asked) == asked


def test_the_server_keeps_a_units_thinking_off(tmp_path):
    """The server rebuilds each unit spec from known keys; thinking_off must survive it."""
    import importlib.util
    from pathlib import Path
    units = tmp_path / "units.json"
    units.write_text(json.dumps([{"name": "inkling_mini", "model": "m/inkling", "port": 8192, "default": True,
                                  "footprint_gb": 22, "engine": "llamacpp",
                                  "thinking_off": INKLING["thinking_off"], "attributes": {"class": "llm"}}]))
    os.environ.update({"HARMONY_LLM_UNITS_FILE": str(units), "HARMONY_DEMAND_LOG_DIR": str(tmp_path / "demand"),
                       "HARMONY_UNIT_COSTS_FILE": str(tmp_path / "unit-costs.jsonl")})
    here = Path(__file__).resolve().parents[1] / "examples" / "harmony-llm" / "server.py"
    spec = importlib.util.spec_from_file_location("harmony_llm_server_thinking", here)
    module = importlib.util.module_from_spec(spec)
    sys.modules["harmony_llm_server_thinking"] = module
    try:
        spec.loader.exec_module(module)
    except Exception as e:  # same guard as the other server-import tests
        import pytest
        pytest.skip(f"harmony-llm server not importable here: {e}")
    assert module.SPECS["inkling_mini"]["thinking_off"] == INKLING["thinking_off"]


def test_an_always_reasoning_unit_gets_its_reasoning_budget_on_top_of_the_callers_limit():
    # zz-whitby 2026-12-02: Inkling asked for no thinking at max_tokens 40 spent all 40 on
    # reasoning_content and returned empty `content`. Its budget now comes on top.
    out = json.loads(model_dialect(INKLING, "chat/completions",
                                   _body(chat_template_kwargs={"enable_thinking": False}, max_tokens=40)))
    assert out["max_tokens"] == 40 + 1024
    out = json.loads(model_dialect(INKLING, "chat/completions",
                                   _body(chat_template_kwargs={"enable_thinking": False},
                                         max_completion_tokens=40)))
    assert out["max_completion_tokens"] == 1064


def test_enable_thinking_false_is_a_parameter_not_a_routing_requirement():
    from engines import can_think_off
    from request_language import derived_requirements
    asked = {"messages": [{"role": "user", "content": "hi"}],
             "chat_template_kwargs": {"enable_thinking": False}}
    # A parameter, not a capability: it never changes which unit is chosen (histo sends
    # enable_thinking:false on every call; deriving it moved and refused them, 2026-12-02).
    assert derived_requirements("chat/completions", asked) == \
        derived_requirements("chat/completions", {"messages": asked["messages"]})
    assert can_think_off(INKLING, {"thinking": True}) is False        # budget only
    assert can_think_off({"name": "qwen"}, {"thinking": True}) is True  # the template switch
    assert can_think_off(INKLING, {"thinking": False}) is True        # never thinks
