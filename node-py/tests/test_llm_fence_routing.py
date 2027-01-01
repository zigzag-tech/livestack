"""Exercise real placement, HTTP routing, and recovery on a changed fleet view."""

import pytest

from test_yakgrid_router import fleet_route, router, wired  # noqa: F401  pytest fixtures


@pytest.mark.parametrize("path", ["chat/completions", "classifier"])
@pytest.mark.parametrize("warm", [True, False])
def test_every_matching_llm_fenced_prevents_dispatch_until_released(wired, path, warm):
    client, node, routes = wired
    view = fleet_route.fleet_view("")
    target = view["hosts"]["gpu"]["nodes"][0]
    target["ready"] = warm
    first, = target["units"]
    first.update(resident=warm, fenced=True)
    first["attributes"]["aa_index"] = 30
    second = {**first, "kind": "long", "resident": False}
    # Healthy but ineligible units cannot supply the missing capability.
    other = {"kind": "tiny", "resident": True, "attributes": {"class": "llm", "aa_index": 10}}
    target["units"] = [first, second, other]
    body = {"model": "require:class=llm,aa_index>=20"}
    if path == "classifier":
        body["questions"] = {"next": {"type": "choice"}}
    else:
        body["messages"] = [{"role": "user", "content": "hello"}]

    result = client.post("/v1/" + path, json=body)
    assert result.status_code == 503
    assert "no fresh, ready llm node satisfies class=llm, aa_index>=20" in result.json()["detail"]
    assert not node.got
    assert routes.rows[-1]["outcome"] == "refused"
    route = routes.rows[-1]["fleet_route"]
    assert not route["chosen"]
    assert any(row["reason"] == "filtered: all matching llm units fenced" for row in route["filtered"])

    # Only one qualifying unit reopens. Older publishers omit the flag.
    del first["fenced"]
    target["ready"] = first["resident"] = True
    assert client.post("/v1/" + path, json=body).status_code == 200
    assert len(node.got) == 1
    assert routes.rows[-1]["outcome"] == "ok"
