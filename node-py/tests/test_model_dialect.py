"""A unit's template spelling of "no thinking" (engines.model_dialect)."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "examples", "harmony-llm"))
from engines import model_dialect  # noqa: E402

INKLING = {"name": "inkling_mini", "engine": "llamacpp", "thinking_off": {"reasoning_effort": "none"}}


def _body(**kw):
    return json.dumps({"messages": [{"role": "user", "content": "hi"}], **kw}).encode()


def test_thinking_off_is_spelled_the_way_the_template_reads_it():
    out = json.loads(model_dialect(INKLING, "chat/completions", _body(chat_template_kwargs={"enable_thinking": False})))
    assert out["chat_template_kwargs"] == {"reasoning_effort": "none", "enable_thinking": False}


def test_a_kwarg_the_caller_set_wins():
    out = json.loads(model_dialect(INKLING, "chat/completions",
                                   _body(chat_template_kwargs={"enable_thinking": False, "reasoning_effort": "low"})))
    assert out["chat_template_kwargs"]["reasoning_effort"] == "low"


def test_anything_else_passes_byte_for_byte():
    for body in (_body(), _body(chat_template_kwargs={"enable_thinking": True}), b"not json"):
        assert model_dialect(INKLING, "chat/completions", body) == body
    asked = _body(chat_template_kwargs={"enable_thinking": False})
    assert model_dialect({"name": "qwen"}, "chat/completions", asked) == asked
    assert model_dialect(INKLING, "embeddings", asked) == asked
