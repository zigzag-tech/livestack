import json
import subprocess
import sys
import threading
import time

from livestack_node import give_way as G


def put(p, **r):
    with open(p, "a") as f:
        f.write(json.dumps(r) + "\n")


def test_only_other_peoples_work_counts():
    f = lambda **r: G.live(json.dumps(r).encode(), "me")
    assert f(decision="grant", kind="asr", request=dict(owner="x")) == "grant asr"
    assert f(decision="defer", reason="no room") and f(decision="load", kind="asr") and f(unit="qwen")
    assert not f(decision="share", request=dict(owner="me")) and not f(decision="grant", request=dict(owner="me"))
    assert not f(decision="observe") and G.live(b"half a li", "me") is None


def test_a_log_is_followed_across_rotation_and_half_written_lines(tmp_path):
    p = tmp_path / "d"; put(p, old=1); l = G.Log(p); assert l.new() == []
    with open(p, "a") as f:
        f.write('{"a"')
    assert l.new() == []
    with open(p, "a") as f:
        f.write(': 1}\n')
    assert l.new() == [b'{"a": 1}']
    p.rename(tmp_path / "d.1"); put(p, b=2); assert l.new() == [b'{"b": 2}']


def test_it_waits_for_quiet_gives_way_fast_and_comes_back(tmp_path):
    p, n = tmp_path / "d", tmp_path / "n"; put(p, decision="grant", kind="asr"); t0 = time.time(); starts, ends = [], []
    job = f"import time,pathlib; p=pathlib.Path({str(n)!r}); k=int(p.read_text()) if p.exists() else 0; p.write_text(str(k+1)); time.sleep(0 if k else 30)"

    def start():
        starts.append(time.time()); c = subprocess.Popen([sys.executable, "-c", job])
        if len(starts) == 1:
            def need():
                time.sleep(.5); put(p, decision="defer", reason="no room"); ends.append(time.time()); c.wait(); ends.append(time.time())
            threading.Thread(target=need).start()
        return c
    assert G.run(start, [p], "me", quiet=1.0, poll=.05) == 0
    assert len(starts) == 2 and starts[0] - t0 > .9 and ends[1] - ends[0] < 1 and starts[1] - ends[1] > .9


def test_a_waiting_claim_on_the_whole_card_counts_and_so_does_silence():
    import http.server
    say = {"in_progress": 0, "draining": None, "restarts": [], "device_leases": []}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.end_headers(); self.wfile.write(json.dumps(say).encode())

        def log_message(self, *a):
            pass
    h = http.server.HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=h.serve_forever, daemon=True).start()
    b = G.Broker(f"http://127.0.0.1:{h.server_port}", "me"); assert b.busy() is None
    say["in_progress"] = 1; assert b.busy() == "a request in progress"
    say.update(in_progress=0, restarts=[{"id": 1}]); assert b.busy() == "a planned restart"
    say.update(restarts=[], device_leases=[{"owner": "me"}]); assert b.busy() is None
    say.update(device_leases=[{"owner": "them"}]); assert b.busy() == "the card is claimed"
    h.shutdown(); h.server_close(); assert [b.busy() for _ in range(3)][-1] == "the broker does not answer"
