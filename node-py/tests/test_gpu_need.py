"""Raw GPU jobs are placed by need: the caller never names a card."""
import pytest

from livestack_node import gpu_run
from livestack_node.gpu_need import GIB, rank, validate


def card(device, *, cap=24, free=24, residents=(), placed=0, leased=None, by=None):
    v = lambda n: {"vram_bytes": n * GIB}
    return {"device": device, "host": device.split("/")[0], "capacity": v(cap), "placed": v(placed),
            "measured_free": v(free), "residents": list(residents), "leased": leased, "leased_by": by}


def advert(host, *cards, ram=32):
    return {"host": host, "cards": list(cards), "hosts": {host: {"ram_bytes": ram * GIB}}}


def facts(**over):
    return {"os": "linux", "arch": "x86_64", "cpus": 16, "disk_free_bytes": 400 * GIB, "paths": {},
            "gpus": {"0": "GPU-zero", "1": "GPU-one"},
            "runner": {"python": "/py", "pythonpath": "/rel"}, **over}


def order(need, adverts, host_facts=None, owner="me", reservations=None):
    rows = rank(validate(need), adverts, host_facts or {a["host"]: facts() for a in adverts}, owner, reservations)
    return rows, {r["device"]: r for r in rows}


def test_an_idle_card_is_chosen_over_one_that_serves_a_model():
    # 2026-12-19: a named card took zz-whitby's while xc-tower's first card held nothing.
    rows, _ = order({"vram_gib": 22}, [advert("whitby", card("whitby/0", free=3, residents=["qwen"], placed=20)),
                                       advert("tower", card("tower/0", free=23.5), card("tower/1", free=3, residents=["qwen"], placed=20))])
    assert rows[0]["device"] == "tower/0" and rows[0]["evicts"] == []


def test_a_models_only_copy_is_never_evicted_the_job_waits():
    rows, by = order({"vram_gib": 20}, [advert("a", card("a/0", free=2, residents=["only"], placed=21)),
                                        advert("b", card("b/0", free=2, residents=["many"], placed=21)),
                                        advert("c", card("c/0", cap=12, free=1, residents=["many"], placed=11))])
    assert [r["device"] for r in rows if r["fits"]] == ["b/0"] and by["b/0"]["evicts"] == ["many"]
    assert by["a/0"]["waits"] and "only resident only" in by["a/0"]["why_not"]


def test_a_unit_split_over_one_hosts_cards_is_one_copy_and_a_leased_copy_is_none():
    _, by = order({"vram_gib": 20}, [advert("a", card("a/0", free=2, residents=["flux"], placed=21),
                                            card("a/1", free=2, residents=["flux"], placed=21)),
                                     advert("b", card("b/0", residents=["flux"], leased="exclusive", by="x"))])
    assert by["a/0"]["waits"] and "only resident flux" in by["a/0"]["why_not"]
    assert by["b/0"]["waits"] and by["b/0"]["why_not"] == "leased by x"


def test_a_reserved_card_goes_first_to_its_owner_and_never_to_anyone_else():
    ads = [advert("a", card("a/0")), advert("b", card("b/0"))]
    rows, _ = order({"vram_gib": 20}, ads, owner="histo", reservations={"b/0": "histo"})
    assert rows[0]["device"] == "b/0"
    _, by = order({"vram_gib": 20}, ads, reservations={"b/0": "histo"})
    assert by["b/0"]["why_not"] == "reserved for histo" and not by["b/0"].get("waits")


@pytest.mark.parametrize("need,host,why", [
    ({"ram_gib": 64}, facts(), "32.0 ram_gib available"),
    ({"disk_gib": 500}, facts(), "400.0 disk_gib available"),
    ({"os": "darwin"}, facts(), "os is linux"),
    ({"paths": ["~/data"]}, facts(paths={"~/data": False}), "path ~/data is not there"),
    ({"disk_gib": 1}, {}, "host does not report its os"),
    ({"disk_gib": 1}, {"os": "linux"}, "host does not report disk"),
    ({"paths": ["~/data"]}, facts(), "host does not report path"),
])
def test_an_unmet_or_unreported_need_refuses_the_host_by_name(need, host, why):
    _, by = order({"vram_gib": 20, **need}, [advert("a", card("a/0"))], {"a": host})
    assert not by["a/0"]["fits"] and why in by["a/0"]["why_not"]


def test_the_job_is_pointed_at_its_own_card_and_an_unidentified_card_is_no_room():
    _, by = order({"vram_gib": 20}, [advert("a", card("a/1"))])
    assert by["a/1"]["cuda_visible"] == "GPU-one"
    _, by = order({"vram_gib": 20}, [advert("a", card("a/1"))], {"a": facts(gpus={})})
    assert by["a/1"]["why_not"] == "host does not report which GPU this card is"


def test_a_card_id_is_the_one_the_nodes_use(monkeypatch):
    from livestack_node import gpu_identity, gpu_need

    class Smi:
        returncode = 0
        def __init__(self, *a, **k): pass
        def communicate(self, timeout): return "GPU-47a5f0db-5be3-6256-3b6f-14f1ff8742d8\n", None
    monkeypatch.setattr(gpu_identity.subprocess, "Popen", Smi)
    monkeypatch.setattr(gpu_identity, "pci_nvidia_cards", lambda: 1)
    assert list(gpu_need._gpus()) == ["4bac2869"]     # xc-tower-ubuntu/4bac2869


def test_a_card_that_can_never_hold_the_job_does_not_wait():
    _, by = order({"vram_gib": 20}, [advert("a", card("a/0", cap=8, free=8)), advert("b", card("b/0", free=4))])
    assert "waits" not in by["a/0"] and by["b/0"]["waits"]


@pytest.mark.parametrize("bad", [None, {}, {"vram_gib": 0}, {"vram_gib": True}, {"vram_gib": 1, "host": "x"},
                                 {"vram_gib": 1, "device_id": "x"}, {"vram_gib": 1, "paths": ["rel"]}])
def test_a_need_that_names_a_host_or_is_malformed_is_refused(bad):
    with pytest.raises(ValueError):
        validate(bad)


def row(device, fits=True, **over):
    return {"device": device, "fits": fits, "evicts": [], **over}


def drive(answers, results, wait=100):
    now, tried = [0.0], []
    plans = iter(answers)

    def attempter(choice, broker, **job):
        tried.append(choice["device"])
        return results[choice["device"]]
    status = gpu_run.run("http://b", "me", {"vram_gib": 20}, wait_seconds=wait, attempter=attempter,
                         planner=lambda *a: {"ranked": next(plans)}, clock=lambda: now[0],
                         sleep=lambda s: now.__setitem__(0, now[0] + s))
    return status, tried


def test_a_card_lost_to_someone_else_sends_the_job_to_the_next_one():
    both = [row("a/0"), row("b/0")]
    assert drive([both, both], {"a/0": (False, 75), "b/0": (True, 0)}) == (0, ["a/0", "b/0"])


def test_a_started_program_is_never_run_twice_even_when_it_exits_75():
    assert drive([[row("a/0"), row("b/0")]], {"a/0": (True, 75)}) == (75, ["a/0"])


def test_it_waits_for_a_busy_card_and_gives_up_at_the_deadline():
    busy = [row("a/0", fits=False, why_not="leased by x", waits=True)]
    assert drive([busy, [row("a/0")]], {"a/0": (True, 0)}) == (0, ["a/0"])
    assert drive([busy] * 9, {}) == (75, [])


def test_a_job_no_card_can_ever_take_fails_at_once_naming_each_card():
    with pytest.raises(ValueError, match="a/0: 8.0 GiB card"):
        drive([[row("a/0", fits=False, why_not="8.0 GiB card, the job needs 20")]], {})


def test_the_started_command_survives_quoting_and_carries_the_lease_bounds():
    script = gpu_run.remote_script({"device": "a/0", "cuda_visible": "GPU-zero", "runner": facts()["runner"]}, "u", owner="me", vram_gib=22,
                                   workdir="~/my dir", max_seconds=3600, marker="m", command=["echo", "a b; rm $x"])
    assert "--device-id a/0" in script and "--max-seconds 3600" in script and "--min-free-gib 22" in script
    assert "--setenv=CUDA_VISIBLE_DEVICES=GPU-zero" in script      # it sees only the card it was given
    assert "--working-directory=\"$HOME\"/'my dir'" in script


def test_the_plan_endpoint_asks_each_host_and_names_the_ones_it_cannot_see(monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from livestack_node import hostd
    from test_hostd_admit_wait import _Broker
    b = _Broker(grant_after=0)
    b.host_id = "a"
    b.capacity_advert = lambda: advert("a", card("a/0", free=3, residents=["m"], placed=20))
    b.link_peers = ["b=http://b:8799", "c=http://c:8799"]
    monkeypatch.setattr(hostd, "_http_json", lambda url, timeout=5: advert(
        *(("b", card("b/0")) if "//b:" in url else ("c", card("c/0")))))

    def post(url, body, timeout=30.0):
        if "//c:" in url:
            raise OSError("down")
        return {"host": "b", **facts()}
    monkeypatch.setattr(hostd, "_post_json", post)
    client = TestClient(hostd.build_app(b))
    doc = client.post("/harmony/gpu/plan", json={"owner": "me", "need": {"vram_gib": 20, "os": "linux"}}).json()
    assert doc["chosen"]["device"] == "b/0" and doc["chosen"]["broker"] == "http://b:8799"
    assert doc["unreachable"][0]["host"] == "c"
    assert next(r for r in doc["ranked"] if r["host"] == "c")["why_not"] == "host does not report its os"
    assert client.post("/harmony/gpu/plan", json={"owner": "me", "need": {"device_id": "b/0"}}).status_code == 400


def test_ram_can_return_before_the_gpu_wait_deadline():
    need = {"vram_gib": 18, "ram_gib": 30}
    hosts = {"a": facts(ram_total_bytes=64*GIB)}
    busy, _ = order(need, [advert("a", card("a/0"), ram=25)], hosts)
    ready, _ = order(need, [advert("a", card("a/0"), ram=32)], hosts)
    assert not busy[0]["fits"] and "25.0 ram_gib" in busy[0]["why_not"]
    assert drive([busy, ready], {"a/0": (True, 0)}) == (0, ["a/0"])
    assert drive([busy]*9, {}) == (75, [])


@pytest.mark.parametrize("host,cap", [
    (facts(ram_total_bytes=16*GIB, paths={"~/data": True}), 24),
    (facts(ram_total_bytes=64*GIB, paths={"~/data": False}), 24),
    (facts(ram_total_bytes=64*GIB, paths={"~/data": True}), 8),
])
def test_low_ram_must_not_hide_a_permanent_mismatch(host, cap):
    rows, _ = order({"vram_gib": 18, "ram_gib": 30, "paths":["~/data"]},
                    [advert("a", card("a/0",cap=cap), ram=5)], {"a":host})
    assert not rows[0]["fits"] and not rows[0].get("waits")


def test_busy_tenant_delays_exclusive_job_even_with_enough_free_vram():
    busy = card("a/0", cap=32, free=20, residents=["llm"], placed=12)
    busy["busy_residents"] = ["llm"]
    idle = card("b/0", free=4, residents=["llm"], placed=20)
    rows, by = order({"vram_gib": 16}, [advert("a", busy), advert("b", idle)])
    assert not by["a/0"]["fits"] and by["a/0"]["waits"]
    assert "busy" in by["a/0"]["why_not"] and "llm" in by["a/0"]["why_not"]
    assert rows[0]["device"] == "b/0" and rows[0]["fits"]
    busy["busy_residents"] = []
    rows, _ = order({"vram_gib": 16}, [advert("a", busy), advert("b", idle)])
    assert rows[0]["device"] == "a/0" and rows[0]["fits"]

def test_the_caller_moves_its_code_before_the_lease_and_fetches_after():
    did = []
    rows = [row("a/0", host="a", broker="http://10.0.0.1:8799"), row("b/0", host="b", broker=None)]
    status = gpu_run.run(["http://unused"], "me", {"vram_gib": 20}, wait_seconds=100, before="push", after="fetch",
                         here=lambda c, h, address: did.append((c, h, address)) or (c == "push" and h == "a"),
                         planner=lambda *_: {"ranked": rows, "asked": "http://10.0.0.2:8799"}, clock=lambda: 0.0,
                         attempter=lambda choice, broker, **_: did.append(("run", choice["host"], broker)) or (True, 3))
    assert status == 3 and did == [("push", "a", "10.0.0.1"), ("push", "b", "10.0.0.2"),
                                   ("run", "b", "http://10.0.0.2:8799"), ("fetch", "b", "10.0.0.2")]


@pytest.fixture
def broker():
    """Real HTTP brokers: `broker(status, body)` -> its base URL."""
    import http.server
    import threading
    servers = []

    def start(status, body):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["content-length"]))
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass
        servers.append(http.server.HTTPServer(("127.0.0.1", 0), Handler))
        threading.Thread(target=servers[-1].serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{servers[-1].server_port}"
    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def test_a_missing_or_old_broker_is_passed_over_and_a_refusal_is_final(broker):
    down, old, good = "http://127.0.0.1:1", broker(404, b"{}"), broker(200, b'{"ranked": []}')
    assert gpu_run.plan([down, old, good], "me", {}) == {"ranked": [], "asked": good}
    with pytest.raises(ValueError, match="the broker refused the plan .400.: bad need"):
        gpu_run.plan([broker(400, b"bad need"), good], "me", {})
    with pytest.raises(ValueError, match="no broker answered.*fleet-brokers-sync"):
        gpu_run.plan([down, old], "me", {})


def test_a_machine_without_a_broker_asks_the_fleet_list(tmp_path, monkeypatch):
    monkeypatch.delenv("HARMONY_GPU_BROKER", raising=False)
    monkeypatch.setenv("LIVESTACK_FLEET_BROKERS_FILE", str(tmp_path / "fleet"))
    assert gpu_run.default_brokers() == ["http://127.0.0.1:8799"]
    (tmp_path / "fleet").write_text("# fleet\na=http://a:8799\nb=http://b:8799\n")
    assert gpu_run.default_brokers() == ["http://127.0.0.1:8799", "http://a:8799", "http://b:8799"]


def test_memory_in_use_now_is_waited_for_and_a_machine_too_small_is_not():
    """2026-12-29: a compile left zz-whitby 0.9 GiB for a moment and the job gave up as if no card could ever take it."""
    ads = [advert("a", card("a/0"), ram=1)]
    for total, waits in ((62, True), (4, None), (None, True)):
        host = facts() if total is None else {**facts(), "ram_total_bytes": total * GIB}
        _, by = order({"vram_gib": 20, "ram_gib": 5}, ads, {"a": host})
        assert not by["a/0"]["fits"] and by["a/0"].get("waits") is waits
