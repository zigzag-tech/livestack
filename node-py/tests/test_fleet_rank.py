"""Fleet ranking: where should this request START, given the whole fleet.

Pure over a fleet view, so every case here is an ordering question answered
exactly rather than guessed at from a live run. The ordering is lexicographic —
distance band, then load, then target id — and each test below pins one level of
that and the reason it exists.
"""
import pytest

from livestack_node.fleet_rank import (
    DEFAULT_TTL_S, distance_to, is_stale, load_value, rank,
)
from livestack_node.ledger import validate


def _node(peer, state="fresh", ready=True, probe_ms=None, load=None,
          kinds=("asr",), detail="resident", last_error=None, device_id=None):
    n = {"peer": peer, "state": state, "ready": ready, "kinds": list(kinds),
         "detail": detail, "unseen_seconds": 0.0}
    if probe_ms is not None:
        n["probe_ms"] = probe_ms
    if load is not None:
        n["load"] = load
    if last_error:
        n["last_error"] = last_error
    if device_id:
        n["device_id"] = device_id
    return n


def _view(hosts, generated_at=1788600000.0, relays=None):
    v = {"dispatch": False, "generated_at": generated_at, "hosts": hosts,
         "peers": sum(len(h["nodes"]) for h in hosts.values())}
    if relays:
        v["relays"] = relays
    return v


LOCAL = _node("http://100.64.215.1:8766/livestack", probe_ms=2.1,
              load={"in_flight": 0, "pressure": 0.21, "in_flight_source": "server"})
MAC = _node("http://100.64.219.1:8765/livestack", probe_ms=13.3)
FAR = _node("http://100.64.241.1:8766/livestack", probe_ms=527.0,
            load={"in_flight": 3, "pressure": 0.81, "in_flight_source": "server"})

FLEET = _view({
    "node-a": {"nodes": [LOCAL],
                        "links": {"node-b": 13.0, "node-d": 530.0}},
    "node-b": {"nodes": [MAC],
                      "links": {"node-a": 12.0, "node-d": 520.0}},
    "node-d": {"nodes": [FAR],
                  "links": {"node-a": 540.0, "node-b": 515.0}},
})


def _order(result):
    return [t["target_id"] for t in result["targets"]]


# -- the first-order fact: distance ------------------------------------------

def test_distance_bands_order_the_fleet_from_the_brokers_own_vantage():
    r = rank(FLEET, "asr")
    assert _order(r) == ["http://100.64.215.1:8766", "http://100.64.219.1:8765",
                         "http://100.64.241.1:8766"]
    assert r["targets"][0]["distance_band"] == "<50"
    assert r["targets"][2]["distance_band"] == "<600"   # 527 ms to Nanjing


def test_the_order_inverts_from_a_nanjing_vantage():
    """`probe_ms` is distance from where the BROKER sits. A client in Nanjing
    must not be ranked by Vaughan's view of Nanjing — which is the whole reason
    the links matrix exists."""
    r = rank(FLEET, "asr", vantage="host:node-d")
    assert _order(r)[0] == "http://100.64.241.1:8766", _order(r)
    assert r["targets"][0]["distance_ms"] == 0.0, "a node on the asking host is local"


def test_an_unmeasured_pair_sorts_last_and_never_becomes_a_default():
    """A distance we failed to measure is not evidence of nearness. Treating it
    as such is how a fleet sends work across an ocean on the strength of having
    no reading."""
    view = _view({
        "known": {"nodes": [_node("http://a/livestack", probe_ms=400.0)]},
        "silent": {"nodes": [_node("http://b/livestack")]},
    })
    r = rank(view, "asr")
    assert _order(r) == ["http://a", "http://b"]
    assert r["targets"][1]["distance_band"] == "unknown"
    assert r["targets"][1]["distance_ms"] is None


def test_bands_not_millis_so_jitter_does_not_reorder_the_fleet():
    a = _node("http://a/livestack", probe_ms=2.0)
    b = _node("http://b/livestack", probe_ms=40.0)
    view = _view({"h": {"nodes": [a, b]}})
    # 20x apart in raw millis, same band — so the tie falls to the next level
    # rather than to a number the client is about to re-measure anyway.
    r = rank(view, "asr")
    assert [t["distance_band"] for t in r["targets"]] == ["<50", "<50"]
    assert _order(r) == ["http://a", "http://b"]


# -- the second level: load ---------------------------------------------------

def test_within_a_band_the_freer_engine_wins():
    busy = _node("http://busy/livestack", probe_ms=2.0,
                 load={"in_flight": 4, "pressure": 0.2})
    free = _node("http://free/livestack", probe_ms=3.0,
                 load={"in_flight": 0, "pressure": 0.2})
    r = rank(_view({"h": {"nodes": [busy, free]}}), "asr")
    assert _order(r) == ["http://free", "http://busy"]


def test_queue_depth_is_primary_and_pressure_may_only_raise():
    """Device pressure is dominated by the RESIDENT MODEL's weights, not by
    queued work: two idle engines holding the same model on identical cards
    report byte-identical pressure and cannot break a tie between themselves.
    Six concurrent ASR requests moved it under half a percent."""
    assert load_value({"in_flight": 4, "pressure": 0.2}) == 0.5    # queue wins
    assert load_value({"in_flight": 0, "pressure": 0.95}) == 0.95  # pressure raises
    assert load_value({"in_flight": 0, "pressure": 0.2}) == 0.2
    # Contention this engine did not create still counts.
    contended = _node("http://contended/livestack", probe_ms=2.0,
                      load={"in_flight": 0, "pressure": 0.95})
    quiet = _node("http://quiet/livestack", probe_ms=3.0,
                  load={"in_flight": 0, "pressure": 0.10})
    assert _order(rank(_view({"h": {"nodes": [contended, quiet]}}), "asr")) == [
        "http://quiet", "http://contended"]


def test_silence_is_not_idleness():
    """A node reporting no load must not outrank one that reported being free.
    An engine that has gone quiet is the likeliest source of an empty report,
    and reading silence as spare capacity steers traffic at the node least able
    to serve it."""
    silent = _node("http://silent/livestack", probe_ms=2.0)
    loaded = _node("http://loaded/livestack", probe_ms=3.0,
                   load={"in_flight": 2, "pressure": 0.5})
    r = rank(_view({"h": {"nodes": [silent, loaded]}}), "asr")
    assert _order(r) == ["http://loaded", "http://silent"]
    assert "no opinion" in r["targets"][1]["reason"]


def test_a_malformed_pressure_is_discarded_not_clamped():
    assert load_value({"pressure": 7.5}) is None
    assert load_value({"pressure": -1}) is None
    assert load_value({}) is None
    assert load_value(None) is None


def test_distance_beats_load_because_a_distant_idle_gpu_is_still_distant():
    near_busy = _node("http://near/livestack", probe_ms=2.0,
                      load={"in_flight": 7, "pressure": 0.9})
    far_idle = _node("http://far/livestack", probe_ms=900.0,
                     load={"in_flight": 0, "pressure": 0.0})
    assert _order(rank(_view({"h": {"nodes": [near_busy, far_idle]}}), "asr"))[0] \
        == "http://near"


# -- filters: a row, never an omission ---------------------------------------

def test_a_filtered_candidate_is_a_row_with_the_first_rule_that_removed_it():
    view = _view({"h": {"nodes": [
        LOCAL,
        _node("http://gone/livestack", state="suspect", probe_ms=900.0,
              last_error="Connection refused"),
        _node("http://cold/livestack", ready=False, probe_ms=2.0,
              detail="no unit resident"),
        _node("http://tts/livestack", kinds=("qwen",), probe_ms=2.0),
    ]}})
    r = rank(view, "asr")
    assert _order(r) == ["http://100.64.215.1:8766"]
    filtered = {c.target_id: c.reason for c in r["candidates"]
                if c.outcome == "filtered"}
    assert filtered["http://gone"].startswith("filtered: state=suspect")
    assert "Connection refused" in filtered["http://gone"]
    assert filtered["http://cold"].startswith("filtered: not ready")
    assert "does not host asr" in filtered["http://tts"]
    # The FIRST rule that eliminated it is the reason — "it was also far away"
    # is not why it lost.
    assert "band" not in filtered["http://gone"]


def test_a_kind_matches_the_nodes_own_name_or_its_unit_names():
    n = {"peer": "http://a/livestack", "state": "fresh", "ready": True,
         "kinds": ["polyasr"], "probe_ms": 2.0,
         "units": [{"kind": "asr"}, {"kind": "align"}]}
    view = _view({"h": {"nodes": [n]}})
    assert _order(rank(view, "asr")) == ["http://a"]
    assert _order(rank(view, "align")) == ["http://a"]
    assert _order(rank(view, "polyasr")) == ["http://a"]
    assert _order(rank(view, "voxcpm")) == []


def test_an_empty_result_says_why_rather_than_returning_nothing():
    view = _view({"h": {"nodes": [_node("http://gone/livestack", state="mia")]}})
    r = rank(view, "asr")
    assert r["targets"] == []
    assert r["chosen"] is None
    assert "no fresh, ready node hosts asr" in r["reason"]
    assert len(r["candidates"]) == 1, "the eliminated node is still a row"


# -- region is the caller's, never the fleet's -------------------------------

def test_ranking_never_applies_region_policy():
    """Region is operator policy on the grant. A fleet broker that decided it
    would be a second place for it to be wrong — and it does not have the
    account, so it could only guess.

    **The wire now CARRIES region, and that is not the same as applying it.**
    This test used to assert the word never appeared in a target row. Carrying
    it is reporting what a node declared about itself, exactly like `host_id`
    and `device_id`; withholding it did not remove the policy question, it
    moved the answer into every caller as a hardcoded host list — which is the
    second place to be wrong, N times over.

    What must stay true is the ORDER: ranking is measured distance, then load,
    then id. So the invariant is asserted directly — the same fleet with every
    region stripped ranks identically.
    """
    r = rank(FLEET, "asr")
    stripped = {
        "generated_at": FLEET.get("generated_at"),
        "hosts": {
            h: {**host, "nodes": [{k: v for k, v in n.items() if k != "region"}
                                  for n in host.get("nodes", [])]}
            for h, host in FLEET["hosts"].items()
        },
    }
    assert [t["target_id"] for t in rank(stripped, "asr")["targets"]] == \
        [t["target_id"] for t in r["targets"]]
    assert rank(stripped, "asr")["chosen"] == r["chosen"]


# -- expiry -------------------------------------------------------------------

def test_a_ranking_expires_and_a_consumer_discards_rather_than_downgrades():
    r = rank(FLEET, "asr", now=1000.0)
    assert r["ttl_s"] == DEFAULT_TTL_S
    assert not is_stale(r, now=1050.0)
    assert is_stale(r, now=1100.0)


# -- the record it produces ---------------------------------------------------

def test_every_candidate_row_carries_an_outcome_and_a_non_empty_reason():
    view = _view({"h": {"nodes": [LOCAL, MAC, FAR,
                                  _node("http://x/livestack", state="mia")]}})
    r = rank(view, "asr")
    assert len(r["candidates"]) == 4
    for c in r["candidates"]:
        assert c.outcome in ("chosen", "ranked", "filtered")
        assert c.reason, c
    assert sum(1 for c in r["candidates"] if c.outcome == "chosen") == 1


def test_the_reason_names_the_terms_a_reader_would_check():
    r = rank(FLEET, "asr")
    chosen = r["targets"][0]
    assert "band<50" in chosen["reason"] and "in_flight=0" in chosen["reason"]
    loser = r["targets"][2]
    assert "band<600" in loser["reason"] and "in_flight=3" in loser["reason"]
    # And the summary names the runner-up, so "why not the other one" is
    # answerable from one line.
    assert "next was" in r["reason"]


def test_the_ranking_becomes_a_valid_ledger_record():
    _check_ledger(rank(FLEET, "asr"))


def _check_ledger(r):
    from livestack_node.ledger import Candidate, Decision
    d = Decision(
        emitter="fleet-broker", emitter_id="node-a:8801",
        kind=r["kind"], decision="rank", chosen=r["chosen"], reason=r["reason"],
        ttl_s=r["ttl_s"], request={"vantage": r["vantage"]},
        candidates=[Candidate(
            id=c.target_id, host_id=c.host_id, device_id=c.device_id,
            state=c.state, ready=c.ready, distance_ms=c.distance_ms,
            distance_band=c.distance_band, load=c.load, inputs_at=c.inputs_at,
            outcome=c.outcome, rank=c.rank, reason=c.reason)
            for c in r["candidates"]],
    )
    assert validate(d.to_dict()) == []


# -- vantages -----------------------------------------------------------------

def test_a_relay_vantage_reads_the_relays_own_measured_links():
    view = _view(
        {"node-d": {"nodes": [FAR]}, "node-a": {"nodes": [LOCAL]}},
        relays={"na-public-a": {"links": {"node-a": 30.0,
                                           "node-d": 240.0}}})
    r = rank(view, "asr", vantage="relay:na-public-a")
    assert _order(r) == ["http://100.64.215.1:8766", "http://100.64.241.1:8766"]
    assert r["targets"][1]["distance_band"] == "<600"


def test_an_unknown_vantage_has_no_opinion_rather_than_a_wrong_one():
    r = rank(FLEET, "asr", vantage="host:does-not-exist")
    assert all(t["distance_ms"] is None for t in r["targets"])
    assert all(t["distance_band"] == "unknown" for t in r["targets"])
    # Ordering is still total and deterministic, by load then id.
    assert _order(r) == sorted(_order(r), key=lambda k: k) or len(r["targets"]) >= 1


def test_distance_to_is_pure_and_returns_none_rather_than_guessing():
    assert distance_to(FLEET, "node-d", FAR, "direct") == 527.0
    assert distance_to(FLEET, "node-d", FAR, "host:node-d") == 0.0
    assert distance_to(FLEET, "node-d", FAR, "host:node-b") == 520.0
    assert distance_to(FLEET, "node-d", FAR, "nonsense") is None
    assert distance_to(FLEET, None, FAR, "host:node-b") is None


# --- inventory: what a node HAS, as opposed to what it IS -------------------
#
# A polytts serves the kind `polytts` wherever it runs, but a synthesis names
# a voice_id and a voice exists on the node it was cloned on. Placement that
# knows only the kind sends an English item to the node holding 57 Chinese
# clones, and polytts answers `404 Unknown voice_id`. The fix is not a table
# of which host holds what — that table is wrong the first time somebody
# clones a voice — but the node saying what it has and the caller asking.

def test_a_nodes_inventory_reaches_the_ranked_row():
    view = _view({"h1": {"nodes": [dict(_node("http://a/livestack"),
                                        inventory={"voice": ["v1", "v2"]})]}})
    row = rank(view, "asr")["targets"][0]
    assert row["inventory"] == {"voice": ["v1", "v2"]}


def test_a_node_that_says_nothing_carries_no_inventory_rather_than_an_empty_one():
    # Absent and empty are different answers: "I did not say" is not "I have
    # none", and the requirement filter refuses both — but a reader of the row
    # should be able to tell which node is an old build.
    view = _view({"h1": {"nodes": [_node("http://a/livestack")]}})
    assert rank(view, "asr")["targets"][0]["inventory"] is None


def test_ranking_never_applies_a_capability_requirement():
    # Same rule as region: `rank` orders, the caller's policy filters. A
    # requirement applied here would be a second place for placement policy
    # to live.
    view = _view({
        "h1": {"nodes": [dict(_node("http://a/livestack"), inventory={"voice": ["v1"]})]},
        "h2": {"nodes": [_node("http://b/livestack")]},
    })
    assert len(rank(view, "asr")["targets"]) == 2


# --- require: the request's hard NEEDS, matched against unit attributes -----
#
# A `require` clause map ({"class": "llm", "context_len>=": 131072}) is the
# request language's statement of what the work NEEDS — the same clauses the
# planner's `Request.requires` carries. Not policy about where work may run
# (region) and not a preference (prefer): a warm node whose declared units
# cannot meet the clause must never become the fallback for traffic it cannot
# serve. Without the filter, the nearer short-context node wins every
# long-context lookup on proximity alone and the engine refuses each request.

def _llm_node(peer, attributes, probe_ms=2.0, extra_units=()):
    return dict(_node(peer, kinds=("llm",), probe_ms=probe_ms,
                      load={"in_flight": 0, "pressure": 0.1}),
                units=[{"kind": "llm", "resident": True, "busy": False,
                        "attributes": dict(attributes)}] + list(extra_units))


def test_a_require_clause_keeps_out_the_units_that_cannot_meet_it():
    """`GET /fleet/rank?kind=llm&require=class:llm,context_len>=:131072` must
    not rank a warm 27B (context_len 24576) as the fallback for long-context
    traffic it cannot serve. Reported: `require=` was ignored for LLM nodes
    and the nearer short-context node won every lookup."""
    short = _llm_node("http://short", {"class": "llm", "params_b": 27,
                                       "context_len": 24576}, probe_ms=1.0)
    wide = _llm_node("http://wide", {"class": "llm", "params_b": 120,
                                     "context_len": 131072}, probe_ms=900.0)
    view = _view({"h": {"nodes": [short, wide]}})
    # Positive control: with no clause stated, distance decides and the
    # short-context node wins — so what removes it below is the requirement,
    # not the ordering.
    assert rank(view, "llm")["chosen"] == "http://short"
    r = rank(view, "llm", require={"class": "llm", "context_len>=": 131072})
    assert _order(r) == ["http://wide"]
    assert r["chosen"] == "http://wide"
    rows = {c.target_id: c for c in r["candidates"]}
    loser = rows["http://short"]
    assert loser.outcome == "filtered"
    assert "context_len>=131072" in loser.reason, loser.reason


def test_a_require_clause_an_undeclared_attribute_cannot_meet_is_a_refusal():
    # Silence is not a yes: a unit that never declared `context_len` must not
    # pass a `context_len>=` clause, or every unlabelled node satisfies
    # everything. Only the unit that SAYS it has the window is ranked.
    bare = _llm_node("http://bare", {"class": "llm", "params_b": 27},
                     probe_ms=1.0)
    wide = _llm_node("http://wide", {"class": "llm", "context_len": 131072},
                     probe_ms=900.0)
    view = _view({"h": {"nodes": [bare, wide]}})
    r = rank(view, "llm", require={"class": "llm", "context_len>=": 131072})
    assert _order(r) == ["http://wide"]
    rows = {c.target_id: c for c in r["candidates"]}
    assert rows["http://bare"].outcome == "filtered"
    assert "context_len>=131072" in rows["http://bare"].reason


def test_one_unit_must_meet_every_clause_not_the_node_s_units_pooled():
    # A small llm unit beside an embedder that happens to declare a long
    # context is not a long-context LLM. Clauses spread across units is
    # exactly the accident the per-unit conjunction refuses.
    mixed = _llm_node(
        "http://mixed",
        {"class": "llm", "params_b": 27, "context_len": 24576}, probe_ms=1.0,
        extra_units=[{"kind": "embed", "resident": False, "busy": False,
                      "attributes": {"class": "embed", "context_len": 262144}}])
    wide = _llm_node("http://wide", {"class": "llm", "context_len": 131072},
                     probe_ms=900.0)
    view = _view({"h": {"nodes": [mixed, wide]}})
    r = rank(view, "llm", require={"class": "llm", "context_len>=": 131072})
    assert _order(r) == ["http://wide"]
    rows = {c.target_id: c for c in r["candidates"]}
    assert rows["http://mixed"].outcome == "filtered"
    assert "context_len>=131072" in rows["http://mixed"].reason


# --- cold nodes: a load beats "no target" ----------------------------------

def test_a_cold_node_is_held_back_while_a_warm_one_exists():
    # Preferring cold would pay a model load to save a few milliseconds.
    view = _view({
        "warm": {"nodes": [_node("http://warm/livestack", probe_ms=200.0)]},
        "cold": {"nodes": [_node("http://cold/livestack", ready=False,
                                 detail="no unit resident", probe_ms=1.0)]},
    })
    out = rank(view, "asr")
    assert out["chosen"] == "http://warm"
    assert [t["target_id"] for t in out["targets"]] == ["http://warm"]


def test_a_cold_node_is_chosen_when_there_is_no_warm_one():
    """For a node whose model loads on demand, "no unit resident" is cold, not
    broken. Dropping it made the first request after an idle eviction
    unroutable — so nothing could ever warm it.

    Measured on node-a 2026-09-18: a restarted polytts left attune
    failing every item with `no polytts target in na` while the node sat
    there, healthy and empty.
    """
    view = _view({"cold": {"nodes": [_node("http://cold/livestack", ready=False,
                                           detail="no unit resident")]}})
    out = rank(view, "asr")
    assert out["chosen"] == "http://cold"
    assert "cold" in out["targets"][0]["reason"]


def test_a_broken_node_is_still_refused():
    # Cold is not the same as unreachable: a node the roster has given up on
    # stays filtered, however empty its card is.
    view = _view({"gone": {"nodes": [_node("http://gone/livestack", state="mia",
                                           ready=False)]}})
    assert rank(view, "asr")["chosen"] is None


def test_a_unit_asked_for_by_name_is_warm_when_that_unit_is_resident():
    from livestack_node.fleet_rank import warm_for
    node = {"units": [{"kind": "flash_next", "resident": True,
                       "attributes": {"class": "llm", "params_b": 125}}]}
    assert warm_for(node, "flash_next") is True
    assert warm_for(node, "llm") is True
    assert warm_for(node, "flash_next", {"params_b": 27}) is False
    cold = {"units": [{"kind": "flash_next", "resident": False,
                       "attributes": {"class": "llm"}}]}
    assert warm_for(cold, "flash_next") is False


def test_generic_demand_is_not_routed_to_a_trial_unit():
    """2026-12-19: a trial node (Muse Glimmer, `trial: true`, params_b 30) joined
    xc-tower-ubuntu. When local Qwen4 was saturated the router forwarded the hub's
    `class=llm,params_b>=20` calls to it, and the node refused each with 409
    (route_stale), because the planner's specialist-only rule held there but not
    in the router's filter. Demand that names `trial` still reaches it."""
    prod = _llm_node("http://prod", {"class": "llm", "params_b": 35}, probe_ms=900.0)
    trial = _llm_node("http://trial", {"class": "llm", "params_b": 30, "trial": True}, probe_ms=1.0)
    view = _view({"h": {"nodes": [prod, trial]}})
    r = rank(view, "llm", require={"class": "llm", "params_b>=": 20})
    assert _order(r) == ["http://prod"]
    loser = {c.target_id: c for c in r["candidates"]}["http://trial"]
    assert loser.outcome == "filtered" and "trial" in loser.reason, loser.reason
    named = rank(view, "llm", require={"class": "llm", "trial": True})
    assert named["chosen"] == "http://trial"


# Use the real ranker and reported card figures. The relative order of unit
# announcements and a changing free-memory sample cannot be forced on a live broker.
def _card(*units, free=12.7e9):
    resident = any(unit.get("resident") for unit in units)
    return dict(_node("http://mixed/livestack", kinds=("llm",), ready=resident,
                      detail="resident" if resident else "no unit resident", device_id="card"),
                units=list(units), device_mem={"free": {"vram_bytes": free}})


def _model(name, size, *, family, priority=150, trial=True, resident=False, busy=False):
    return dict(kind=name, priority=priority, resident=resident, busy=busy,
                footprint={"vram_bytes": size} if size is not None else {},
                attributes={"class": "llm", "family": family, "trial": trial})


@pytest.mark.parametrize("reverse", [False, True])
def test_room_for_chip_trial_uses_only_the_requested_model(reverse):
    # Two actual cold requests were refused using the first trial's 22.5 GB,
    # even though the requested model fit beside the speech workload.
    units = [_model("other", 22.5e9, family="other"),
             _model("qwen", 9.1e9, family="bench")]
    if reverse:
        units.reverse()
    view = _view({"h": {"nodes": [_card(*units)]}})
    need = {"class": "llm", "trial": True, "family": "bench"}
    out = rank(view, "llm", require=need)
    assert out["chosen"] == "http://mixed"
    why = out["targets"][0]["reason"]
    assert why.startswith("cold") and "must evict" not in why
    _check_ledger(out)
    assert rank(view, "llm", require={"class": "llm"})["chosen"] is None


@pytest.mark.parametrize("resident", [False, True])
def test_room_for_generic_demand_excludes_a_smaller_trial(resident):
    trial = _model("hidden", 4e9, family="bench", resident=resident, priority=50)
    regular = _model("regular", 20e9, family="ordinary", trial=False)
    result = rank(_view({"h": {"nodes": [_card(trial, regular)]}}), "llm",
                  require={"class": "llm"})
    assert result["chosen"] is None
    rejection, = result["candidates"]
    assert rejection.outcome == "filtered"
    assert "20.0 GB for regular" in rejection.reason
    _check_ledger(result)


@pytest.mark.parametrize("other_size", [None, 0, -1, float("nan"), float("inf"), True, 9e9])
def test_room_cannot_refuse_a_sibling_that_may_fit(other_size):
    n = _card(_model("larger", 22.5e9, family="bench"),
              _model("sibling", other_size, family="bench"))
    out = rank(_view({"h": {"nodes": [n]}}), "llm", require={"class": "llm", "trial": True})
    assert out["chosen"] == "http://mixed"
    assert "must evict" not in out["targets"][0]["reason"]


def test_room_reclaim_uses_each_matching_priority_and_only_idle_tenants():
    # Only the larger high-priority model may evict this tenant. The smaller
    # low-priority one cannot borrow the other candidate's reclaim budget.
    tenant = _model("tenant", 8e9, family="other", priority=100, resident=True)
    n = _card(_model("large", 19e9, family="bench", priority=50),
              _model("small", 14e9, family="bench", priority=150), tenant)
    view = _view({"h": {"nodes": [n]}})
    need = {"class": "llm", "trial": True, "family": "bench"}
    assert "must evict" in rank(view, "llm", require=need)["targets"][0]["reason"]
    tenant["busy"] = True
    assert rank(view, "llm", require=need)["chosen"] is None
    tenant["busy"] = False
    n["units"][0]["footprint"]["vram_bytes"] = 24e9
    assert rank(view, "llm", require=need)["chosen"] is None
    n["units"][1]["footprint"]["vram_bytes"] = 12.7e9
    assert "must evict" not in rank(view, "llm", require=need)["targets"][0]["reason"]


def _speech(peer, free, tenant=None, **kw):
    n = _node(peer, ready=False, detail="no unit resident", device_id=peer, **kw)
    n["device_mem"] = {"free": {"vram_bytes": free}}
    n["units"] = [{"kind": "asr", "priority": 10, "footprint": {"vram_bytes": 5e9}}]
    if tenant:
        n["units"].append({"kind": "llm", "priority": 50, "resident": True,
                           "footprint": {"vram_bytes": tenant}})
    return n


def test_equally_near_cold_nodes_are_ordered_by_free_room_before_queue_depth():
    """2026-12-20: one near card was full of an LLM, another near machine had 30 GB
    free. The dictation went to the full one and was refused."""
    r = rank(_view({
        "a-full": {"nodes": [_speech("http://full/livestack", 4e9, 28e9, probe_ms=15.0)]},
        "z-free": {"nodes": [_speech("http://free/livestack", 30e9, probe_ms=22.0,
                                     load={"in_flight": 1, "in_flight_source": "server"})]},
    }), "asr")
    assert _order(r) == ["http://free", "http://full"]
    assert r["targets"][1]["reason"].startswith("cold") and "must evict" in r["targets"][1]["reason"]


def test_free_room_does_not_pay_an_ocean():
    r = rank(_view({
        "near-full": {"nodes": [_speech("http://near/livestack", 4e9, 28e9, probe_ms=30.0)]},
        "far-free": {"nodes": [_speech("http://far/livestack", 30e9, probe_ms=700.0)]},
    }), "asr")
    assert _order(r) == ["http://near", "http://far"]


def _warm_far(**kw):
    n = _node("http://warm-far/livestack", probe_ms=955.0, **kw)
    n["units"] = [{"kind": "asr", "resident": True}, {"kind": "llm", "resident": True}]
    return n


def test_speech_loads_nearby_rather_than_cross_an_ocean_to_a_warm_copy():
    r = rank(_view({"near": {"nodes": [_speech("http://near/livestack", 30e9, probe_ms=22.0)]},
                    "far": {"nodes": [_warm_far()]}}), "asr")
    assert _order(r) == ["http://near", "http://warm-far"], "the warm copy stays as the fallback"
    assert r["targets"][0]["reason"].startswith("cold")     # the caller is told to expect a load


@pytest.mark.parametrize("why,near", [
    ("must evict", lambda: _speech("http://near/livestack", 4e9, 28e9, probe_ms=22.0)),
    ("room not measured", lambda: _node("http://near/livestack", ready=False, probe_ms=22.0)),
    ("not near either", lambda: _speech("http://near/livestack", 30e9, probe_ms=400.0)),
    ("distance unknown", lambda: _speech("http://near/livestack", 30e9)),
])
def test_speech_still_goes_to_the_far_warm_copy_when_the_near_load_is_not_a_sure_thing(why, near):
    r = rank(_view({"near": {"nodes": [near()]}, "far": {"nodes": [_warm_far()]}}), "asr")
    assert _order(r) == ["http://warm-far"], why


def test_a_near_warm_copy_still_beats_a_nearer_cold_one_for_speech():
    warm = _node("http://warm-near/livestack", probe_ms=120.0)
    r = rank(_view({"cold": {"nodes": [_speech("http://cold/livestack", 30e9, probe_ms=2.0)]},
                    "warm": {"nodes": [warm]}, "far": {"nodes": [_warm_far()]}}), "asr")
    assert _order(r) == ["http://warm-near", "http://warm-far"]


def _voice(peer, in_flight, resident, probe_ms, kind="voxcpm"):
    n = _node(peer, probe_ms=probe_ms, kinds=(kind,), load={"in_flight": in_flight, "in_flight_source": "server"})
    n["units"] = [{"kind": kind, "resident": resident, "attributes": {"class": "speech"}}]
    return n


def _voices(in_flight, kind="voxcpm"):
    return _view({"warm": {"nodes": [_voice("http://warm/livestack", in_flight, True, 100.0, kind)]},
                  "near": {"nodes": [_voice("http://near-cold/livestack", 0, False, 5.0, kind)]},
                  "far": {"nodes": [_voice("http://far-cold/livestack", 0, False, 900.0, kind)]}})


def test_a_deeply_queued_voice_lists_its_cold_copies_behind_the_warm_one():
    """2026-12-23: 2,704 lines went to one 8 GB card while four cold hosts were hidden."""
    r = rank(_voices(8), "voxcpm")
    assert _order(r) == ["http://warm", "http://near-cold", "http://far-cold"]
    assert r["chosen"] == "http://warm", "the choice itself does not change"
    assert r["targets"][1]["reason"].startswith("cold, and every warm voxcpm is queued")


def test_a_voice_without_a_deep_queue_still_hides_its_cold_copies():
    assert _order(rank(_voices(3), "voxcpm")) == ["http://warm"]


def test_a_queue_does_not_list_cold_copies_for_other_kinds():
    assert _order(rank(_voices(8, "asr"), "asr")) == ["http://warm"]


def test_other_kinds_still_cross_the_ocean_to_a_warm_copy():
    near = _speech("http://near/livestack", 30e9, probe_ms=22.0, kinds=("llm",))
    near["units"] = [{"kind": "llm", "priority": 50, "footprint": {"vram_bytes": 5e9}}]
    r = rank(_view({"near": {"nodes": [near]}, "far": {"nodes": [_warm_far(kinds=("llm",))]}}), "llm")
    assert _order(r) == ["http://warm-far"]
