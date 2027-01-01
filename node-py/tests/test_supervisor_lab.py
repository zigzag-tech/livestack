"""The supervisor lab: the simulated world, its commands, and what the teacher may know."""
import random

import pytest

from supervisor_lab import commands as C
from supervisor_lab import teacher, trial, worlds
from supervisor_lab.observe import text
from supervisor_lab.sim import Job, Sim, Spec


def clogged():
    s = Sim([Spec("M1", "speech", 6.3, 8, 10, 1, 4, 6.3, 8), Spec("M2", "image", 22, 40, 30, .1, 1, 22, 40)],
            {"C1": 25.5})
    s.add(Job("J1", "M2", 0, 60, 60, 60, .1))
    for i, t in ((2, 300), (3, 330)):
        s.add(Job(f"J{i}", "M1", t, 1, 5, 5, 1, 20.))
    return s


def test_bulk_work_refuses_speech_and_a_cancel_prevents_it():
    a = clogged(); a.run(1200)
    assert a.n["refused"] == 2
    b = clogged(); b.run(280)
    assert C.apply(b, "cancel J1 2m; reserve speech 7 5m") == []
    b.run(6000)
    assert b.n["refused"] == 0 and b.total() < a.total()
    assert not b.jobs, "the cancelled job came back by itself and finished"


def test_a_cancel_charges_the_lost_work():
    s = clogged(); s.run(290)
    before = s.cost["redo"]; C.apply(s, "cancel J1 2m")
    assert s.cost["redo"] - before == pytest.approx(.1 * (290 - 280))


def test_yield_stops_at_the_item_boundary():
    s = clogged(); s.run(290); C.apply(s, "yield J1 5m")
    assert s.jobs["J1"].state == "running"
    s.run(345)
    assert s.jobs["J1"].state == "waiting" and ("M2", "C1") not in s.res and s.cost["redo"] == 0


def test_keep_survives_an_impatient_request_and_then_ends():
    s = Sim([Spec("M1", "llm", 19, 5, 110, .3, 2, 19, 5), Spec("M2", "llm", 20, 5, 110, .3, 2, 20, 5)], {"C1": 24})
    s.add(Job("J1", "M1", 0, 1, 2, 2, .3, 60.)); s.run(30)
    assert C.apply(s, "keep M1 10m") == []
    s.add(Job("J2", "M2", 100, 1, 2, 2, .3, 60.)); s.run(500)
    assert ("M1", "C1") in s.res and s.n["refused"] == 1
    s.run(700)
    assert not s.res, "nothing keeps it after the constraint ends"


@pytest.mark.parametrize("line", ["none", "keep M1 10m", "yield J1 2m; reserve speech 7 20m"])
def test_the_language_accepts(line):
    C.parse(line)


@pytest.mark.parametrize("line", ["", "NONE", "keep M1", "delete M1", "keep M1 10m;drop M2", "reserve cats 7 5m",
                                  "drop M1; drop M2; drop M3; drop M4"])
def test_the_language_rejects(line):
    s = clogged(); s.run(100); before = (dict(s.res), dict(s.cons))
    assert C.apply(s, line) and (dict(s.res), dict(s.cons)) == before


def test_speech_and_unsafe_jobs_are_never_cancelled():
    s = clogged(); s.jobs_safe = False; s.run(302)
    s.jobs["J1"].safe = False
    assert C.apply(s, "cancel J1 2m") and C.apply(s, "pause speech 5m") and s.jobs["J1"].state == "running"


def test_a_fork_never_changes_the_original():
    s = worlds.make(3); s.run(2400); a = text(s), s.total(), len(s.q)
    for i in range(3):
        f = s.fork(); [C.apply(f, l) for l in C.options(f)[:6]]; f.run(s.now + 1500)
        g = worlds.imagine(s, i, 900); g.run(s.now + 900)
    assert (text(s), s.total(), len(s.q)) == a
    s.run(s.end); t = worlds.make(3); t.run(t.end)
    assert s.total() == pytest.approx(t.total())


def test_the_teacher_cannot_see_the_hidden_truth():
    """Two worlds that look the same now, with different secrets, get the same advice."""
    a = worlds.make(3); a.run(2400); b = a.fork()
    for sp in b.specs.values():
        sp.true_load_s *= 5
    for j in b.jobs.values():
        j.true_s *= 3
    b.q = [e for e in b.q if e[2] != "arrive"]
    loaded = [r for r in b.res.values()]
    assert loaded or b.jobs
    assert text(a) == text(b)
    assert teacher.choose(a, 2, 600, 1, 1, 3) == teacher.choose(b, 2, 600, 1, 1, 3)


def test_no_supervisor_equals_one_that_says_none():
    for every in (30.0, 600.0, "random"):
        for seed in range(6):
            assert trial.run(seed, lambda s, l: "none", every)["cost"] == pytest.approx(trial.run(seed)["cost"])


def test_random_valid_commands_never_break_the_world():
    for seed in range(12):
        r = random.Random(seed)
        x = trial.run(seed, lambda s, l: r.choice(C.options(s)), 120.0)
        assert x["n_jobs"] and x["cost"] >= 0


def test_worlds_run_side_by_side_match_worlds_run_alone():
    many = trial.run_many(range(5), lambda vs: [C.options(s)[-1] for s, _ in vs], 300.0)
    assert many == [trial.run(i, lambda s, _l: C.options(s)[-1], 300.0) for i in range(5)]


def test_the_teacher_reports_only_scores_from_the_careful_round():
    for t in (1200, 2400, 3600):
        s = worlds.make(3); s.run(t)
        best, sc = teacher.choose(s, 3, 600, 1, 1, 3)
        assert best in sc and "none" in sc and len(sc) <= 4


def test_a_driving_models_line_is_always_marked():
    from supervisor_lab import dataset
    s = worlds.make(3); s.run(2400)
    for said in C.options(s)[1:]:
        _, x = dataset.example(s, None, 3, random.Random(0), said)
        assert x["said"] == said and said in x["scores"] and x["scores"]["none"] == 0


def test_the_text_says_which_idle_rule_is_in_force_and_old_examples_can_be_reworded():
    import json
    from supervisor_lab import dataset, retext
    said = []
    for idle in ("today", "breakeven"):
        s = worlds.make(3, idle=idle); s.run(2400)
        x = dataset.example(s, 2000, 3, random.Random(0), "none")[1] or dataset.example(s, 2000, 3, random.Random(1), "none")[1]
        said.append([l.split(", stays ")[1].split(":")[0] for l in x["text"].split("\n") if ", stays " in l])
        again = json.loads(retext.one(json.dumps(dict(x, text=x["text"].split("\n")[0] + "\nold"))))
        assert again == x
    assert said[0] != said[1]


def small(*jobs):
    s = Sim([Spec("M1", "speech", 5, 3, 10, 1, 4, 5, 3), Spec("M2", "llm", 7.5, 5, 110, .3, 2, 7.5, 5),
             Spec("M3", "image", 7, 5, 30, .1, 1, 7, 5), Spec("M4", "embed", 2, 2, 130, .3, 4, 2, 2)], {"C1": 8.3})
    for i, (k, t, items) in enumerate(jobs):
        s.add(Job(f"J{i}", k, t, items, 2, 2, 1., 20. if k == "M1" else 60.))
    s.run(30)
    return s


@pytest.mark.parametrize("line", ["keep M2 60m", "reserve llm 8 60m"])
def test_no_hold_for_a_chat_model_can_turn_speech_away(line):
    s = small(("M2", 0, 1), ("M1", 100, 1), ("M4", 112, 1), ("M1", 135, 1), ("M4", 150, 1), ("M1", 170, 1))
    assert C.apply(s, line) == []
    s.run(300)
    assert not [e for e in s.log if e[1] == "refused" and e[3] == "speech"]
    assert not [e for e in s.log if e[1] == "unload" and e[2] == "M1" and e[0] < 170]


def test_a_keep_still_holds_off_bulk_work_that_ranks_higher():
    s = small(("M2", 0, 1), ("M3", 100, 5))
    C.apply(s, "keep M2 10m"); s.run(400)
    assert ("M2", "C1") in s.res and ("M3", "C1") not in s.res
    s.run(1500)
    assert not s.jobs


def test_a_reservation_for_speech_holds_off_everyone_else():
    s = small(("M2", 100, 1), ("M1", 120, 1))
    C.apply(s, "reserve speech 5 5m"); s.run(140)
    assert ("M2", "C1") not in s.res and s.n["refused"] == 0


def test_recorded_requests_become_a_world():
    from supervisor_lab import traffic
    units = {"asr": (6, 20, 10, 1), "voxcpm": (7, 30, 20, 1), "qwen4_35b": (20, 10, 110, 3)}
    rs = [[1000 + 4 * i, "voxcpm", 3.0, "served", "node"] for i in range(10)]           # one caller's list
    rs += [[1500, "voxcpm", None, "deferred", "node"], [1100, "asr", 2.0, "served", "node"],
           [1200, "qwen4_35b", 9.0, "ok", "chat"], [100, "qwen4_35b", 5.0, "ok", "chat"]]
    s = traffic.make(sorted(rs), {"a": 24.0}, units, 900.0)
    s.run(s.end)
    assert s.n["jobs"] == 4 and s.total() > 0            # 10 in one job, 1 alone, 1 speech, 1 chat
    assert s.item_est["M2"] == 5.0                       # known beforehand, not read from the future


def test_imagined_callers_look_like_the_recorded_past_and_never_like_the_hidden_future():
    from supervisor_lab import traffic
    units = {"flux": (18, 20, 30, 1), "qwen4_35b": (20, 10, 110, 3)}
    rs = [[300.0 * i, "flux", 60.0, "served", "node"] for i in range(40)]                 # one picture at a time
    future = [[12000.0 + 200 + i, "qwen4_35b", 9.0, "ok", "chat"] for i in range(50)]
    s = traffic.make(sorted(rs + future), {"a": 24.0}, units, 11000.0)
    s.run(900.0)
    new = [x for f in range(20) for _, _, w, x in worlds.imagine(s, f, 1200.0).q if w == "arrive"]
    assert new and {j.kind for j in new} == {"M1"} and {j.items for j in new} == {1}
    assert 2 <= len(new) / 20 <= 6                       # one per five minutes, for twenty minutes


def test_a_long_hold_pays_for_the_work_it_leaves_waiting():
    s = Sim([Spec("M1", "llm", 20, 20, 110, .3, 3, 20, 20), Spec("M2", "image", 20, 20, 30, .1, 1, 20, 20)], {"C1": 24.0})
    s.end, s.item_est, s.long, s.ids_j, s.past = 7200.0, {"M1": 3.0, "M2": 60.0}, 1.0, 0, []
    s.add(Job("J1", "M1", 0.0, 1, 3.0, 3.0, .3, 60.0))
    s.run(40.0)
    for i in range(5):
        s.add(Job(f"J{i + 2}", "M2", 41.0, 2, 60.0, 60.0, .1, None))
    s.run(42.0)
    sc = teacher.score(s, ["none", "keep M1 20m", "keep M1 60m"], 2)
    assert sc["keep M1 60m"][0] < sc["keep M1 20m"][0] - 100


def test_a_hold_gives_way_to_a_single_request_after_a_minute():
    s = Sim([Spec("M1", "llm", 20, 10, 110, .3, 3, 20, 10), Spec("M2", "image", 20, 10, 115, .1, 1, 20, 10)], {"C1": 24.0})
    s.add(Job("J1", "M1", 0.0, 1, 3.0, 3.0, .3, 60.0)); s.run(40.0)
    assert C.apply(s, "keep M1 20m") == []
    s.add(Job("J2", "M2", 41.0, 1, 30.0, 30.0, .1, None))
    s.run(95.0); assert s.jobs["J2"].state == "waiting" and not any(r.spec.kind == "M2" for r in s.res.values())
    s.run(170.0); assert "J2" not in s.jobs or s.jobs["J2"].state == "running"


def test_varied_visits_have_a_different_rhythm_in_every_world():
    from statistics import median
    def gaps(seed, every):
        ts = []
        trial.run(seed, lambda s, last: ts.append(s.now) or "none", every)
        return [b - a for a, b in zip(ts, ts[1:])]
    g = [gaps(i, "varied") for i in range(12)]
    m = [median(x) for x in g if x]
    assert min(m) < 120 and max(m) > 600 and g[3] == gaps(3, "varied")


def test_mixed_worlds_are_new_repeatable_and_run(monkeypatch):
    from supervisor_lab import traffic
    monkeypatch.setattr(traffic.Mix, "units", {"asr": (6, 20, 10, 1), "voxcpm": (7, 30, 20, 1),
                                               "flux": (18, 20, 30, 1), "qwen4_35b": (20, 10, 110, 3)})
    monkeypatch.setattr(traffic.Mix, "sources", {u: [[(60.0 * i, 3.0) for i in range(n)] for n in (5, 50)]
                                                 for u in traffic.Mix.units})
    a = [trial.run(traffic.Mix(i)) for i in range(12)]
    assert a == [trial.run(traffic.Mix(i)) for i in range(12)]
    assert len({x["cost"] for x in a}) == 12 and all(x["n_jobs"] for x in a)


def test_cousins_of_a_failure_keep_its_models_and_differ():
    from supervisor_lab import traffic
    units = {"voxcpm": (7, 30, 20, 1), "qwen4_35b": (20, 10, 110, 3)}
    rs = [[100.0 * i, ("voxcpm", "qwen4_35b")[i % 2], 3.0, "", ""] for i in range(140)]
    traffic.Near.cases = [[{"a": 24.0}, units, rs, 7200.0]]
    a = [trial.run(traffic.Near(i)) for i in range(6)]
    assert a == [trial.run(traffic.Near(i)) for i in range(6)] and len({x["cost"] for x in a}) == 6
    assert {p.cls for p in traffic.Near(1)().specs.values()} == {"tts", "llm"}


def test_the_supervisor_is_an_area_of_the_regrind(tmp_path, capsys):
    import gzip, json
    pytest.importorskip("regrind", reason="clone zigzag-tech/regrind and put it on PYTHONPATH")
    from regrind import Loop
    from supervisor_lab import area, traffic
    units = {"voxcpm": (7, 30, 20, 1), "qwen4_35b": (20, 10, 110, 3)}
    (tmp_path / "hosts.json").write_text(json.dumps({"h": dict(ssh="", start=0, cards={"a": 24.0}, units=units)}))
    (tmp_path / "traffic").mkdir()
    with gzip.open(tmp_path / "traffic/h.jsonl.gz", "wt") as f:
        for i in range(300):
            f.write(json.dumps([100.0 * i, ("voxcpm", "qwen4_35b")[i % 2], 3.0, "", ""]) + "\n")
    (tmp_path / "cases.json").write_text(json.dumps({"h 7200": dict(group="h", side="learn"), "h 14400": dict(group="h", side="test")}))
    l = Loop(area.Supervisor(tmp_path))
    l.run("none"); l.run("teacher"); l.report("teacher")
    assert set(l.results("teacher")) == {"h 7200", "h 14400"}
    l.explain("teacher", "h 7200"); assert "END" in capsys.readouterr().out
    l.area.similar(["h 7200"], tmp_path / "near.gz"); l.area.sources(l, tmp_path / "mix.gz")
    traffic.Near.cases = json.load(gzip.open(tmp_path / "near.gz", "rt")); assert trial.run(traffic.Near(1))["n_jobs"]


def test_other_words_keep_the_meaning_and_answers_translate_both_ways():
    from supervisor_lab.vary import vary
    t = ("Last visit: 5m ago.\nC1: 24GB, 3.0 free\nC2: 8GB, 8.0 free\nM1 speech 6GB loads in 20s, stays 15m: on C1, busy; asked 1 in 5m, 2 in 30m\n"
         "M2 llm 20GB loads in 9s, stays 60s: not loaded; asked 0 in 5m, 0 in 30m\nWaiting for M2: 1, oldest 5s\nJ12 M1 single: running, about 3s left\n"
         "R4: keep M1, 7m left\n5m ago: you said keep M1 20\nNote: C2 is reserved for other work, in 5m\nNote: demo, keep speech fast, in 9m")
    seen = set()
    for i in range(200):
        v, to, back = vary(t, random.Random(i)); seen.add(v)
        for l in ("none", "keep M2 20m", "load M2 C2", "cancel J12 2m; reserve speech 6 20m", "lift R4"):
            assert back(to(l)) == l and C.parse(to(l)) is not None
        m = to("M1")
        assert f"{m} speech 6GB" in v and f": keep {m}, 7m left" in v and f"you said keep {m} 20" in v and "24GB, 3.0 free" in v
        assert to("C2") in next(l for l in v.split("\n") if l.endswith(", in 5m") and l.startswith("Note"))
    assert len(seen) > 190 and {vary(t, random.Random(i))[1]("M1") for i in range(200)} >= {f"M{i}" for i in range(1, 21)}
    _, _, back = vary(t, random.Random(1))
    assert C.apply(worlds.make(3), back("keep M19 20m; keep M18 20m; keep M17 20m"))      # an invented label stays invalid


def test_trivial_and_hopeless_worlds_are_not_taught():
    from supervisor_lab.dataset import worth
    assert not worth(dict(cost=1, n_refused=0, n_jobs=9)) and not worth(dict(cost=1e5, n_refused=400, n_jobs=900))
    assert worth(dict(cost=300, n_refused=1, n_jobs=40))


def test_a_retried_request_is_counted_once(tmp_path, monkeypatch, capsys):
    import json
    from supervisor_lab import extract
    d = tmp_path / ".cache/livestack/demand"; d.mkdir(parents=True); monkeypatch.setenv("HOME", str(tmp_path))
    w = lambda p, rows: p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    w(d.parent / "decisions-h.jsonl", [
        dict(ts=5, decision="defer", reason="no room: align needs {'vram_bytes': 1}", request=dict(request_id="a")),
        dict(ts=6, decision="grant", kind="align", request=dict(request_id="a")),
        dict(ts=7, decision="grant", kind="asr", request=dict(request_id="b"))])
    w(d / "node-h-1.jsonl", [dict(ts=7, unit="asr", held_s=2.0, outcome="served", purpose="real", admit_id="b")])
    w(d / "h.jsonl", [dict(ts=20, unit="qwen4_35b", elapsed_ms=8000, queue_ms=3000, outcome="ok")])
    extract.main("h")
    assert [json.loads(l) for l in capsys.readouterr().out.splitlines()] == [
        [5, "align", None, "granted", "broker"], [7, "asr", 2.0, "served", "node"], [12.0, "qwen4_35b", 5.0, "ok", "chat"]]
