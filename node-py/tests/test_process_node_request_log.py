"""What a process node records about each request, for the learned-demand policy
(openspec `harmony-learns-who-is-waiting`), and that a health probe is not demand."""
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
        assert (await c.post("/v1/x", json={}, headers={"x-harmony-purpose": "probe"})).status_code == 503
        assert (await c.post("/v1/x", json={}, headers={"x-harmony-purpose": "typo"})).status_code == 503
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
    monkeypatch.delenv("HARMONY_DEMAND_LOG_AGE_DAYS", raising=False)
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
