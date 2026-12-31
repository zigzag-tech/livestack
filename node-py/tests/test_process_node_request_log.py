"""What a process node records about each request, for the learned-demand policy
(openspec `yakgrid-learns-who-is-waiting`), and that a health probe is not demand."""
import asyncio
import json
import time

import httpx
import pytest

from livestack_node.process_node import ProcessNode, RequestLog, create_app


def node(tmp_path, **extra):
    cfg = dict(host_id="h", node_id="h:1", kind="polyasr", device_id="h/gpu0", port=0,
               worker_port=1, argv=["true"], env={}, default_unit="asr",
               units=[{"kind": "asr", "footprint": {"vram_bytes": 1}}],
               footprints_file="/nonexistent/fp.jsonl",
               **{"demand_log_age_days": 30, "demand_log_dir": str(tmp_path), **extra})
    n = ProcessNode(cfg)
    n._alive = lambda: False
    return n


def rows(n):
    n.demand.writer.submit(lambda: None).result(5)
    return [json.loads(l) for l in n.demand.path.read_text().splitlines()]


def granted(n, after=0.0):
    async def admit(unit, owner, wait_s, leases):
        await asyncio.sleep(after)
        token = f"t{time.monotonic()}"
        n.holds[token] = asyncio.current_task()
        n.last_used = time.monotonic()
        return token
    n._admit_and_warm = admit


@pytest.mark.anyio
async def test_a_served_request_says_what_it_would_wait_and_what_it_did(tmp_path):
    n = node(tmp_path)
    granted(n, after=.05)
    token = await n.begin("asr", wait_s=30)
    await asyncio.sleep(.05)
    n.finish(token)
    [r] = rows(n)
    assert (r["unit"], r["purpose"], r["outcome"], r["wait_budget_s"], r["cold"]) == (
        "asr", "real", "served", 30, True)
    assert r["waited_s"] >= .05 and r["held_s"] >= .05
    assert not {"owner", "sessionId", "context"} & set(r)


@pytest.mark.anyio
async def test_leaving_while_it_loads_is_recorded_as_giving_up(tmp_path):
    n = node(tmp_path)
    granted(n, after=10)
    task = asyncio.create_task(n.begin("asr"))
    await asyncio.sleep(.05)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    [r] = rows(n)
    assert r["outcome"] == "gave_up" and r["waited_s"] >= .04 and r["held_s"] is None
    assert r["wait_budget_s"] is None, "unknown is null, not zero"


@pytest.mark.anyio
async def test_a_refusal_is_recorded_with_the_planners_words(tmp_path, monkeypatch):
    n = node(tmp_path)

    class Resp:
        def raise_for_status(self): pass
        def json(self): return {"granted": False, "reason": "flux is kept 422s"}

    async def post(*a, **k): return Resp()
    monkeypatch.setattr(n.http, "post", post)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(n)), base_url="http://t") as c:
        assert (await c.post("/v1/x", json={}, headers={"x-yakgrid-purpose": "probe"})).status_code == 503
        assert (await c.post("/v1/x", json={}, headers={"x-yakgrid-purpose": "typo"})).status_code == 503
    a, b = rows(n)
    assert a["outcome"] == b["outcome"] == "refused" and "flux is kept 422s" in a["why"]
    assert [a["purpose"], b["purpose"]] == ["probe", "real"], "an unknown word hides nobody"


@pytest.mark.anyio
async def test_a_probe_neither_extends_the_window_nor_counts_as_a_return(tmp_path):
    n = node(tmp_path, idle_seconds=60, keep_warm_after_use_s=600)
    granted(n)
    n.finish(await n.begin("asr"))                       # a person
    used = n.last_used = n.last_used - 500
    n.finish(await n.begin("asr", purpose="probe"))
    assert n.last_used == used, "500 s idle before the probe, and after it"
    assert len(n.use_gaps) == 0
    n.finish(await n.begin("asr"))
    assert n.last_used > used and len(n.use_gaps) == 1


@pytest.mark.anyio
async def test_a_worker_only_a_probe_started_is_released_at_the_floor(tmp_path):
    n = node(tmp_path, idle_seconds=60, keep_warm_after_use_s=600)
    granted(n)
    n.finish(await n.begin("asr", purpose="probe"))
    assert time.monotonic() - n.last_used < 5 and n.keep_warm_window() == 60


def test_no_age_window_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv("YAKGRID_DEMAND_LOG_AGE_DAYS", raising=False)
    n = node(tmp_path, demand_log_age_days=None)
    n.demand.record(ts=1)
    assert n.demand.status() == {"enabled": False, "written": 0, "failed": 0}
    assert not list(tmp_path.iterdir())


def test_the_log_is_bounded_by_size_files_and_age(tmp_path):
    now = [1000.0]
    log = RequestLog(tmp_path / "r.jsonl", max_age_s=100, max_bytes=200, clock=lambda: now[0])
    for i in range(60):
        log._append({"ts": now[0], "n": i, "pad": "x" * 40})
    files = sorted(tmp_path.iterdir())
    assert len(files) == RequestLog.FILES and all(f.stat().st_size < 300 for f in files)
    now[0] = time.time() + 10_000                        # long after every file was written
    log._append({"ts": now[0], "n": 99})
    log._append({"ts": now[0], "n": 100})
    left = "".join(f.read_text() for f in tmp_path.iterdir())
    assert '"n":100' in left and '"n":59' not in left
    assert log.failed == 0


def test_a_config_without_a_node_id_still_starts(tmp_path):
    assert ProcessNode(dict(kind="asr", device_id="h/gpu0", worker_port=1, argv=["true"], env={},
                            default_unit="asr", footprints_file="/nonexistent/fp.jsonl",
                            demand_log_dir=str(tmp_path),
                            units=[{"kind": "asr", "footprint": {"vram_bytes": 1}}]))


def decisions(n):
    n.residency.writer.submit(lambda: None).result(5)
    return [json.loads(l) for l in n.residency.path.read_text().splitlines()]


class Child:
    pid = 0
    async def wait(self): return 0


def loaded(n, monkeypatch, busy=False):
    """`asr` resident in a running worker whose control calls all succeed."""
    monkeypatch.setattr("os.killpg", lambda *a: None)
    n.process, n.resident = Child(), {"asr"}
    n._alive = lambda: n.process is not None

    async def request(method, path, **kw):
        if path.endswith("/evict"): return {"resident": []}
        return {"units": [{"kind": "asr", "resident": "asr" in n.resident, "busy": busy}]}
    n._request = request


@pytest.mark.anyio
async def test_an_idle_unload_says_why_and_what_it_knew(tmp_path, monkeypatch):
    n = node(tmp_path, idle_seconds=60)
    loaded(n, monkeypatch)
    n.last_used -= 61
    await n.sweep()
    [r] = decisions(n)
    assert (r["action"], r["units"], r["reason"], r["window_s"]) == ("unload", ["asr"], "idle", 60)
    assert r["idle_s"] >= 61 and r["resident"] == ["asr"], "the state before it acted"
    assert r["alternatives"] == ["keep", "unload"] and r["probability"] == 1 and r["policy"]


@pytest.mark.anyio
async def test_keeping_is_sampled_not_written_on_every_sweep(tmp_path, monkeypatch):
    n = node(tmp_path, idle_seconds=60)
    loaded(n, monkeypatch)
    n._kept_noted = float("-inf")
    for _ in range(5): await n.sweep()
    [r] = decisions(n)
    assert (r["action"], r["reason"]) == ("keep", "within_window")


@pytest.mark.anyio
async def test_an_eviction_and_a_refused_one_are_both_recorded(tmp_path, monkeypatch):
    n = node(tmp_path)
    loaded(n, monkeypatch, busy=True)
    with pytest.raises(Exception): await n.evict("asr")
    loaded(n, monkeypatch)
    await n.evict("asr")
    assert [(r["action"], r["reason"]) for r in decisions(n)] == [
        ("keep", "eviction_refused_busy"), ("unload", "evicted")], "one unload, one record"


@pytest.mark.anyio
async def test_a_load_records_how_long_it_took_and_a_failed_one_its_error(tmp_path, monkeypatch):
    n = node(tmp_path)

    async def start(budgets=None): await asyncio.sleep(.02)
    async def request(method, path, **kw): return {"resident": ["asr"]}
    n._start, n._request = start, request
    await n.warm("asr")
    n.resident = set()
    async def broken(budgets=None): raise RuntimeError("no room")
    n._start = broken
    with pytest.raises(RuntimeError): await n.warm("asr")
    good, bad = decisions(n)
    assert (good["action"], good["units"], good["displaced"]) == ("load", ["asr"], []) and good["load_s"] >= .02
    assert (bad["action"], bad["reason"]) == ("load_failed", "RuntimeError")


@pytest.mark.anyio
async def test_a_broken_log_never_breaks_a_decision(tmp_path, monkeypatch):
    n = node(tmp_path, idle_seconds=60)
    loaded(n, monkeypatch)
    n.residency = None
    n.last_used -= 61
    await n.sweep()
    assert n.process is None


@pytest.mark.anyio
async def test_a_request_carries_its_id_and_entry_region_and_nothing_malformed(tmp_path, monkeypatch):
    n = node(tmp_path)

    class Resp:
        def raise_for_status(self): pass
        def json(self): return {"granted": False, "reason": "full"}
    asked = []
    async def post(*a, **k): asked.append(k["json"]["id"]); return Resp()
    monkeypatch.setattr(n.http, "post", post)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(n)), base_url="http://t") as c:
        await c.post("/v1/x", json={}, headers={"x-request-id": "r-1", "x-yakgrid-client-region": "cn"})
        await c.post("/v1/x", json={}, headers={"x-request-id": "a b", "x-yakgrid-client-region": "x" * 200})
    a, b = rows(n)
    assert (a["request_id"], a["client_region"]) == ("r-1", "cn")
    assert (b["request_id"], b["client_region"]) == (None, None)
    assert [a["admit_id"], b["admit_id"]] == asked and len(set(asked)) == 2, "joins the broker's record"


@pytest.mark.anyio
async def test_a_worker_that_dies_is_recorded_once_when_the_node_notices(tmp_path):
    n = node(tmp_path)
    del n._alive                                       # the real one
    n.process, n.resident = Child(), {"asr"}
    n.process.returncode = -9
    assert not n._alive() and not n._alive() and n.resident == set()
    [r] = decisions(n)
    assert (r["action"], r["units"], r["reason"]) == ("unload", ["asr"], "worker_exited")
