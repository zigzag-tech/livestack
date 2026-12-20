"""Which unit answers a request — the question a caller must be able to trust.

Measured on node-a 2026-09-18: a request whose body said
`"model": "llm_title"` (a 27B) came back `200 OK` with
`"model": "cyankiwi/Qwen3.5-9B-AWQ-4bit"` in the response — a 9B — and
nothing in the exchange said a substitution had happened. Every chat request
derives `class=llm` from its PATH, that derived clause was ANDed into the
requirement unconditionally, and a non-None requirement meant the `model`
field was never read at all. The request was then resolved as "any unit of
class llm, preferring one already resident", and the 9B was the warm one.

These tests pin the two halves: what the caller NAMES is honoured, and what
the request IMPLIES is still derived when the caller named nothing.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1] / "examples" / "harmony-llm" / "server.py"


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    """The real module, with a units file of its own."""
    import json
    units = tmp_path_factory.mktemp("units") / "units.json"
    units.write_text(json.dumps([
        {"name": "llm_title", "model": "twolven/Qwen3.8-27B-abliterated-AWQ-MTP",
         "port": 8189, "footprint_gb": 21,
         "attributes": {"class": "llm", "params_b": 27, "refusals": "abliterated",
                        "vision": True}},
        {"name": "llm_small", "model": "cyankiwi/Qwen3.5-9B-AWQ-4bit",
         "port": 8197, "footprint_gb": 12,
         "attributes": {"class": "llm", "params_b": 9}},
    ]))
    import os
    os.environ["HARMONY_LLM_UNITS_FILE"] = str(units)
    spec = importlib.util.spec_from_file_location("harmony_llm_server", HERE)
    module = importlib.util.module_from_spec(spec)
    sys.modules["harmony_llm_server"] = module
    try:
        spec.loader.exec_module(module)
    except Exception as e:                      # vLLM/torch absent in CI
        pytest.skip(f"harmony-llm server not importable here: {e}")
    return module


def test_a_named_unit_is_the_one_named(srv):
    assert srv._named_unit("llm_title") == "llm_title"
    assert srv._named_unit("twolven/Qwen3.8-27B-abliterated-AWQ-MTP") == "llm_title"


def test_naming_nothing_is_not_naming_the_first_one(srv):
    # The distinction the routing turns on: "no opinion" must be TELLABLE from
    # "asked for something", or a caller's choice cannot be honoured.
    assert srv._named_unit("local") is None
    assert srv._named_unit("") is None
    assert srv._named_unit("some-model-we-do-not-have") is None


def test_a_caller_with_no_opinion_still_gets_a_unit(srv):
    # The legacy path, unchanged: every existing caller sends `local`.
    assert srv._unit_for_model("local") == "llm_title"
    assert srv._unit_for_model("") == "llm_title"


def test_unknown_model_fallback_is_logged_once(srv, capsys):
    srv._WARNED_UNKNOWN_MODELS.clear()
    assert srv._unit_for_model("harmony-nope") == "llm_title"
    assert srv._unit_for_model("harmony-nope") == "llm_title"
    out = capsys.readouterr().out
    assert out.count("names no declared unit") == 1 and "harmony-nope" in out
    srv._unit_for_model("local")
    assert "'local'" not in capsys.readouterr().out


def test_the_path_still_implies_a_class(srv):
    # The derivation itself is right and stays: an embeddings request must not
    # be routed to a generation unit.
    assert srv._derived_requirements("chat/completions", {})["class"] == "llm"
    assert srv._derived_requirements("embeddings", {})["class"] == "embed"


def test_an_image_still_implies_vision(srv):
    body = {"messages": [{"content": [{"type": "image_url", "image_url": {}}]}]}
    assert srv._derived_requirements("chat/completions", body).get("vision") is True


def test_the_named_unit_satisfies_what_the_path_implies(srv):
    # `llm_title` is class llm, so naming it in a chat request implies nothing
    # it cannot do — the check that decides whether a warning is printed.
    assert srv._local_satisfies("llm_title", {"class": "llm"})
    assert not srv._local_satisfies("llm_title", {"class": "embed"})


def test_an_undeclared_attribute_is_not_a_yes(srv):
    # Which is why naming a unit warns rather than refuses: a unit's attribute
    # list is routinely thinner than the unit.
    assert not srv._local_satisfies("llm_small", {"refusals": "abliterated"})


def test_request_is_counted_before_its_unit_becomes_resident(srv):
    observed = []

    def ensure():
        observed.append(int(srv._busy))
        return object()

    before = int(srv._busy)
    assert srv._ensure_while_counted(ensure) is not None
    assert observed == [before + 1]
    # A successful load hands the count through send to the response body.
    assert int(srv._busy) == before + 1
    srv._busy.release()


def test_request_count_is_released_when_unit_load_fails(srv):
    def ensure():
        raise RuntimeError("load failed before resident")

    before = int(srv._busy)
    with pytest.raises(RuntimeError, match="before resident"):
        srv._ensure_while_counted(ensure)
    assert int(srv._busy) == before


def test_unit_alias_names_its_unit_not_the_default(srv, monkeypatch):
    """A caller's own name for a model must reach that unit, not the default."""
    monkeypatch.setitem(srv.SPECS["llm_small"], "aliases", ["harmony-small"])
    assert srv._unit_for_model("harmony-small") == "llm_small"
    assert srv._named_unit("harmony-small") == "llm_small"
    assert srv._named_unit("harmony-other") is None


def test_ensure_never_runs_on_the_event_loop(srv):
    """Pins the 2026-10-21 wedge: `manager.ensure` blocks for a whole engine
    start, and called inline in the async handler it froze the loop (listen
    queue full, /health dead for ~30 min)."""
    import inspect
    src = inspect.getsource(srv._proxy_impl)
    assert "run_in_executor(\n                _ENSURE_POOL, lambda: _ensure_on_gpu(unit, ctx.get(\"evictions_seen\")))" in src


def test_enable_thinking_false_chooses_the_same_unit_as_without_it(srv, monkeypatch):
    # 2026-12-02: deriving `thinking_off` from enable_thinking:false (5c73a1b9) refused
    # histo's story writer and moved its aa_index>=20 calls to another unit. A generation
    # parameter must not change which unit is chosen.
    def candidates(body):
        req = srv._requirement_from(body)
        derived = srv._derived_requirements("chat/completions", body)
        req = srv._and_derived(req, derived) if req is not None else derived
        return sorted(n for n in srv.SPECS if srv._local_satisfies(n, req))
    # An always-reasoning unit, as inkling_mini is: thinking, and "off" only budgets it.
    inkling = {**srv.SPECS["llm_title"], "name": "inkling", "extra_args": "--reasoning-parser qwen3",
               "attributes": {"class": "llm", "params_b": 26, "family": "inkling"},
               "thinking_off": {"thinking_budget_tokens": 1024}}
    monkeypatch.setitem(srv.SPECS, "inkling", inkling)
    assert srv._attributes_for(inkling)["thinking_off"] is False
    for model in ("require:class=llm,params_b>=20", "require:class=llm,family=inkling",
                  "require:class=llm"):
        plain = {"model": model, "messages": [{"role": "user", "content": "hi"}]}
        off = {**plain, "chat_template_kwargs": {"enable_thinking": False}}
        assert candidates(off) == candidates(plain) and candidates(plain)


def test_a_constrained_answer_implies_structured_output(srv):
    # A grammar, a json_schema or a JSON response_format is honoured only by an engine
    # that enforces it; flash_next (Strata) ignores them and answered free text.
    for body in ({"grammar": 'root ::= "x"'}, {"json_schema": {}},
                 {"response_format": {"type": "json_object"}},
                 {"response_format": {"type": "json_schema", "json_schema": {"schema": {}}}}):
        assert srv._derived_requirements("chat/completions", body).get("structured_output") is True
    # Not a constraint: plain text, an empty grammar, and vLLM's structured_outputs, which
    # decision heads send to Strata on purpose and read from logprobs.
    for body in ({}, {"grammar": ""}, {"response_format": {"type": "text"}},
                 {"structured_outputs": {"choice": ["a", "b"]}}):
        assert "structured_output" not in srv._derived_requirements("chat/completions", body)
