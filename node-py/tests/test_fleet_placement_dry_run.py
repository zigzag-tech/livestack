"""The fleet placement ranker, dry run (increment 3): ranks hosts for a catalog unit and
says why each can or cannot take it. It places nothing."""
from livestack_node.fleet_placement import FETCH_S, LOAD_S, rank

GB = 1e9
FLUX = {"unit_id": "f", "names": ["flux_2_dev_depth_int8"], "max_devices": 2,
        "identity": {"engine": "", "attributes": {"class": "imagegen"}},
        "footprint": {"vram_bytes": 40.2 * GB, "ram_bytes": 26.5 * GB},
        "footprint_by_cards": {"2": {"vram_bytes": 40.2 * GB}},
        "served_by": {"x|n": {"host": "xc-tower-ubuntu"}}}


def card(dev, free):
    return {"device": dev, "free": {"vram_bytes": free * GB}}


def test_the_host_that_serves_it_ranks_first_and_a_card_short_host_is_refused_with_why():
    adverts = [
        {"host": "whitby", "engines": ["llamacpp"], "cards": [card("w/0", 25)],
         "hosts": {"whitby": {"ram_bytes": 49 * GB}}},
        {"host": "xc-tower-ubuntu", "engines": ["vllm"], "cards": [card("a", 23.8), card("b", 23.3)],
         "hosts": {"xc-tower-ubuntu": {"ram_bytes": 30 * GB}}, "load_s": {"flux_2_dev_depth_int8": 509}},
        {"host": "twins", "engines": [], "cards": [card("t/0", 24), card("t/1", 24)],
         "hosts": {"twins": {"ram_bytes": 100 * GB}}},
        {"host": "tight", "engines": [], "cards": [card("s/0", 24), card("s/1", 24)],
         "hosts": {"tight": {"ram_bytes": 10 * GB}}},
    ]
    r = rank(FLUX, adverts, {"twins": 40.0})
    assert [e["host"] for e in r if e["fits"]] == ["xc-tower-ubuntu"]
    first = r[0]
    assert first["cards"] == 2 and first["terms"] == {"fetch_s": 0.0, "load_s": 509.0, "distance_s": 0.0}
    twins = next(e for e in r if e["host"] == "twins")
    # room, but no node there serves it: not a fit (2026-12-03, an MLX host ranked first)
    assert not twins["fits"] and twins["room"] and "serves no node" in twins["why_not"]
    assert twins["terms"]["fetch_s"] == FETCH_S and twins["terms"]["load_s"] == LOAD_S
    why = {e["host"]: e.get("why_not", "") for e in r if not e["fits"]}
    assert "25.0 GB free" in why["whitby"] and "40.2 GB (2 cards)" in why["whitby"]
    assert "(1 card, unmeasured)" in why["whitby"]
    assert "host RAM" in why["tight"]


def test_an_engine_the_host_lacks_or_no_placeable_card_is_a_refusal():
    llm = {**FLUX, "identity": {"engine": "strata", "attributes": {"class": "llm"}}, "max_devices": 1}
    r = rank(llm, [{"host": "a", "engines": ["vllm"], "cards": [card("a/0", 25)]},
                   {"host": "b", "engines": ["strata"], "cards": []}])
    assert [e["why_not"] for e in r] == ["runs no strata engine", "advertises no card its broker places on"]


def test_the_endpoint_ranks_a_catalog_unit_and_places_nothing(monkeypatch):
    import pytest
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from livestack_node import hostd
    from livestack_node.planner import Unit
    from livestack_node.unit_catalog import UnitCatalog
    from test_hostd_admit_wait import _Broker

    b = _Broker(grant_after=0)
    b.host_id, b.link_peers, b.link_ms = "a", [], {}
    b.catalog = UnitCatalog()
    b.catalog.observe([("llm", Unit("llm", {"vram_bytes": 10 * GB}, engine="vllm",
                                    attributes={"class": "llm"}), "a", "n")])
    b.capacity_advert = lambda: {"host": "a", "engines": ["vllm"], "cards": [card("a/0", 20)],
                                 "hosts": {}}
    c = TestClient(hostd.build_app(b))
    uid = c.get("/harmony/units").json()["units"][0]["unit_id"]
    doc = c.get(f"/harmony/placement?unit_id={uid}").json()
    assert doc["dry_run"] is True and doc["ranked"][0]["fits"] and doc["ranked"][0]["host"] == "a"
    assert b.passes == 0                                   # no plan, no warm
    assert c.get("/harmony/placement?unit_id=nope").status_code == 404


def test_a_host_where_the_unit_is_resident_costs_nothing():
    r = rank({**FLUX, "max_devices": 1}, [
        {"host": "x", "engines": [], "cards": [{"device": "x/0", "free": {"vram_bytes": 0},
                                                "residents": ["flux_2_dev_depth_int8"]}]},
        {"host": "y", "engines": [], "cards": [card("y/0", 48)]}])
    assert r[0]["host"] == "x" and r[0]["resident"] and r[0]["cost_s"] == 0.0


def test_a_card_kept_for_training_or_under_an_exclusive_lease_is_not_room(tmp_path, monkeypatch):
    """2026-12-03: drama3 ranked zz-tower0's on-demand training card as a fit, because its
    node serves drama3 there between rounds. A reserved card is the owner's, even idle."""
    import json
    from livestack_node.fleet_placement import load_reservations
    drama = {"unit_id": "d", "names": ["drama3"], "max_devices": 1, "identity": {"engine": ""},
             "footprint": {"vram_bytes": 19.3 * GB},
             "served_by": {"1": {"host": "tower0"}, "2": {"host": "xc"}, "3": {"host": "two"}}}
    path = tmp_path / "fleet-reservations.json"
    path.write_text(json.dumps({"tower0/047c": {"owner": "histo-reader", "for": "on-demand training"}}))
    monkeypatch.setenv("LIVESTACK_FLEET_RESERVATIONS_FILE", str(path))
    adverts = [{"host": "tower0", "engines": [], "cards": [card("tower0/047c", 23)]},
               {"host": "xc", "engines": [], "cards": [card("xc/a", 23),
                {**card("xc/b", 23), "leased": "exclusive", "leased_by": "operator"}]},
               {"host": "two", "engines": [], "cards": [{**card("two/0", 24), "leased": "exclusive"}]}]
    r = {e["host"]: e for e in rank(drama, adverts, reservations=load_reservations())}
    assert [h for h, e in r.items() if e["fits"]] == ["xc"] and r["xc"]["devices"] == ["xc/a"]
    assert r["tower0"]["room"] is False and r["tower0"]["why_not"] == "reserved_for_histo-reader"
    assert r["two"]["why_not"] == "reserved_for_exclusive_lease"
    monkeypatch.setenv("LIVESTACK_FLEET_RESERVATIONS_FILE", str(tmp_path / "none"))
    assert load_reservations() == {}


def test_a_serving_host_whose_weights_are_gone_is_fetched_to_from_one_that_has_them():
    """OpenSpec 3.2/3.3: the advert lists the weight cache; a host whose node serves the unit but
    lacks its weights costs a fetch and names where to fetch from."""
    row = {**FLUX, "served_by": {"x|n": {"host": "xc-tower-ubuntu"}, "y|n": {"host": "other"}}}
    adverts = [
        {"host": "xc-tower-ubuntu", "engines": [], "cards": [card("a", 23.8), card("b", 23.3)],
         "hosts": {"xc-tower-ubuntu": {"ram_bytes": 30 * GB}},
         "weights": [{"unit_id": "f", "weights": "path:/w", "present": False}]},
        {"host": "other", "engines": [], "cards": [card("o/0", 10)],
         "hosts": {"other": {"ram_bytes": 30 * GB}},
         "weights": [{"unit_id": "f", "weights": "path:/w", "present": True}]},
    ]
    r = {e["host"]: e for e in rank(row, adverts)}
    x = r["xc-tower-ubuntu"]
    assert x["fits"] and x["weights_missing"] and x["weights_from"] == ["other"]
    assert x["terms"]["fetch_s"] == FETCH_S
    adverts[0]["weights"][0]["present"] = True
    x = {e["host"]: e for e in rank(row, adverts)}["xc-tower-ubuntu"]
    assert not x.get("weights_missing") and x["terms"]["fetch_s"] == 0.0
