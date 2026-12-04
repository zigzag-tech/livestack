"""Ready is per-NODE; residency is per-UNIT. Conflating them hands out a node
that cannot serve what it was picked for.

Measured on node-a 2026-09-23: `node-a-gpu0` reported
`ready: true` with only a 0.6B embedder resident, advertised `kinds: ['llm']`,
sorted first, and had no vLLM of its own — so it won every `kind=llm` lookup and
proxied each request upstream through a serialising hop. One call answered in
0.9 s; twenty-five concurrent gave p50 7.5 s and blew 10 deadlines. Every check
from outside said healthy, because at concurrency 1 it was.
"""
from livestack_node.fleet_rank import rank, warm_for


def unit(kind, cls, resident):
    return {"kind": kind, "priority": 30, "residency": 2,
            "footprint": {"vram_bytes": 1}, "resident": resident, "busy": False,
            "attributes": {"class": cls}}


def node(peer, units, ready=True, state="fresh", probe=10.0):
    return {"peer": peer, "state": state, "ready": ready, "kinds": ["llm"],
            "detail": "serving", "unseen_seconds": 0.0, "probe_ms": probe,
            "device_id": "d", "units": units, "load": {"in_flight": 0}}


def view(*nodes):
    return {"generated_at": 1000.0,
            "hosts": {f"h{i}": {"nodes": [n]} for i, n in enumerate(nodes)}}


EMBED_ONLY = [unit("embed_multi", "embed", True), unit("llm_title", "llm", False)]
LLM_WARM = [unit("embed_multi", "embed", False), unit("llm_title", "llm", True)]


# --- the predicate -----------------------------------------------------------
def test_a_node_holding_only_an_embedder_is_not_warm_for_llm():
    assert warm_for(node("http://a", EMBED_ONLY), "llm") is False
    assert warm_for(node("http://a", EMBED_ONLY), "embed") is True


def test_a_node_holding_the_kind_is_warm_for_it():
    assert warm_for(node("http://b", LLM_WARM), "llm") is True


def test_a_node_that_publishes_no_class_is_UNKNOWN_not_cold():
    """A node predating per-unit attributes must behave exactly as before, or
    this change silently removes working capacity from every fleet."""
    bare = [{"kind": "llm_title", "resident": True}]
    assert warm_for(node("http://c", bare), "llm") is None
    assert warm_for(node("http://c", []), "llm") is None
    assert warm_for({"peer": "http://c"}, "llm") is None


# --- the ordering ------------------------------------------------------------
def test_the_llm_request_goes_to_the_node_that_holds_an_llm():
    """The whole point: equidistant, both `ready`, and only one can serve."""
    r = rank(view(node("http://embed-only", EMBED_ONLY, probe=5.0),
                  node("http://llm-warm", LLM_WARM, probe=40.0)), "llm", now=1000.0)
    assert r["chosen"] == "http://llm-warm", r["reason"]
    # And it says why the loser lost. Cold rows are not offered as `targets`
    # (that would be handing out the thing we just declined), so the reason
    # lands in the candidate set the ledger records.
    rows = {c.target_id: c for c in r["candidates"]}
    assert "no llm unit resident" in rows["http://embed-only"].reason
    assert "embed_multi" in rows["http://embed-only"].reason


def test_the_class_compared_against_is_the_NODE_kind_it_was_asked_for():
    """`rank`'s `kind` is the node-level kind a caller asks for (`llm`,
    `polyasr`), and a unit's `class` is what that unit IS. They meet here: a
    node advertising `kinds: ['llm']` is warm for that ask only while some
    llm-class unit is resident on it. Nothing asks `rank` for `embed` today —
    embedding demand arrives as a `require` clause against an llm node — so
    this is deliberately a test of the predicate, not of a second node kind.
    """
    assert warm_for(node("http://a", EMBED_ONLY), "llm") is False
    assert warm_for(node("http://a", LLM_WARM), "llm") is True


def test_a_cold_node_is_still_used_when_nothing_warm_exists():
    """`warm first, ALWAYS` — not `warm only`. Dropping the cold node outright
    is what made the first request after an idle eviction unroutable, so nothing
    could ever warm it again."""
    r = rank(view(node("http://embed-only", EMBED_ONLY)), "llm", now=1000.0)
    assert r["chosen"] == "http://embed-only"


def test_distance_still_decides_between_two_warm_nodes():
    """The correction is a warmth test, not a new ordering. Among nodes that can
    all serve the kind, the documented contract still holds."""
    r = rank(view(node("http://near", LLM_WARM, probe=5.0),
                  node("http://far", LLM_WARM, probe=900.0)), "llm", now=1000.0)
    assert r["chosen"] == "http://near", r["reason"]


# --- speech nodes: the node's own kind, and "nothing resident" -----------------
def speech_node(peer, resident, classed=True, probe=10.0):
    units = [{"kind": k, "resident": resident and k == "asr",
              **({"attributes": {"class": "speech"}} if classed else {})}
             for k in ("asr", "align", "diarize")]
    n = node(peer, units, probe=probe)
    n["kinds"] = ["polyasr"]
    return n


def test_a_classed_speech_node_is_warm_for_its_own_kind_when_its_unit_is_resident():
    assert warm_for(speech_node("http://s", True), "polyasr") is True
    assert warm_for(speech_node("http://s", False), "polyasr") is False


def test_a_node_whose_units_all_say_not_resident_is_cold_even_without_class():
    assert warm_for(speech_node("http://u", False, classed=False), "polyasr") is False


def test_a_cold_unclassed_node_no_longer_outranks_a_nearer_cold_classed_one():
    # 2026-12-04: a far, cold, unclassed facade was "unknown, so warm" and won every
    # cn dictation over a near, cold, classed one.
    r = rank(view(speech_node("http://far-unclassed", False, classed=False, probe=None),
                  speech_node("http://near-classed", False, probe=20.0)), "polyasr", now=1000.0)
    assert r["chosen"] == "http://near-classed", r["reason"]


# --- capacity: a device that cannot hold the unit now is not a candidate -----
def capacity_node(peer, free_gb, probe=10.0, device="dev-a", residents=()):
    units = [{"kind": "asr", "priority": 10, "footprint": {"vram_bytes": 8e9},
              "resident": False, "attributes": {"class": "speech"}}]
    n = node(peer, units, probe=probe)
    n.update(kinds=["polyasr"], device_id=device,
             device_mem={"capacity": {"vram_bytes": 24e9}, "free": {"vram_bytes": free_gb * 1e9}})
    return n


def other(device, kind, prio, gb, busy=False):
    return {"peer": "http://llm", "state": "fresh", "ready": True, "kinds": ["llm"],
            "device_id": device, "units": [{"kind": kind, "priority": prio, "resident": True,
                                            "busy": busy, "footprint": {"vram_bytes": gb * 1e9}}]}


def test_a_full_device_is_filtered_with_its_numbers_not_discovered_by_a_refusal():
    r = rank(view(capacity_node("http://near-full", 1.3, probe=5.0),
                  capacity_node("http://far-roomy", 20.0, probe=200.0, device="dev-b")),
             "polyasr", now=1000.0)
    assert r["chosen"] == "http://far-roomy", r["reason"]
    full = [c for c in r["candidates"] if c.target_id == "http://near-full"]
    assert full and "cannot fit polyasr" in full[0].reason and "1.3 GB" in full[0].reason


def test_memory_an_idle_lower_priority_resident_would_yield_counts_as_room():
    v = view(capacity_node("http://shared", 2.0, probe=5.0),
             other("dev-a", "llm_title", 30, 9.0))
    assert rank(v, "polyasr", now=1000.0)["chosen"] == "http://shared"


def test_a_busy_or_higher_priority_resident_does_not_count_as_room():
    v = view(capacity_node("http://shared", 2.0, probe=5.0),
             other("dev-a", "llm_title", 30, 9.0, busy=True))
    assert rank(v, "polyasr", now=1000.0)["chosen"] is None


def test_no_memory_measurement_is_no_opinion():
    n = capacity_node("http://unmeasured", 0.0)
    n.pop("device_mem")
    assert rank(view(n), "polyasr", now=1000.0)["chosen"] == "http://unmeasured"


def test_a_node_publishing_device_memory_as_byte_counts_is_ranked_not_crashed():
    # harmony-llm publishes {"capacity": n, "free": n} (bytes), process nodes a dict per
    # dimension. 2026-12-04: the na router raised on its first LLM route (dict-only read).
    full = capacity_node("http://near-full", 1.3, probe=5.0)
    full["device_mem"] = {"capacity": 24e9, "free": 1.3e9}
    roomy = capacity_node("http://far-roomy", 20.0, probe=200.0, device="dev-b")
    roomy["device_mem"] = {"capacity": 24e9, "free": 20e9}
    r = rank(view(full, roomy), "polyasr", now=1000.0)
    assert r["chosen"] == "http://far-roomy", r["reason"]
