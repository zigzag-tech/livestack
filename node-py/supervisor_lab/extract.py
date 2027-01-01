"""One content-free row per request from a host's YakGrid logs, on stdout as JSON lines.

    python3 extract.py HOST < /dev/null > requests.jsonl      (standard library only; runs on the host)
Row: [start, unit, seconds it ran or null, outcome, where it was read]. No ids, owners or text.
A caller that asks again keeps its request id, so its retries are one row."""
import glob
import json
import os
import re
import sys


def lines(pattern):
    for f in sorted(glob.glob(os.path.expanduser("~/.cache/livestack/" + pattern)), key=os.path.getmtime):
        if f.endswith(".gz") or "residency" in f or "routes" in f:
            continue
        with open(f, errors="replace") as h:
            for l in h:
                try:
                    yield json.loads(l)
                except ValueError:
                    pass


def unit_of(r):
    return r.get("kind") or (m := re.search(r"([\w.]+) needs \{", r.get("reason") or "")) and m.group(1)


def main(host):
    out, node, chat, asked = [], set(), set(), {}
    for r in lines("demand/node-*.jsonl*"):
        node.add(r.get("admit_id"))
        if r.get("purpose") == "real":
            out.append([r["ts"], r["unit"], r.get("held_s"), r["outcome"], "node"])
    for r in lines(f"demand/{host}*.jsonl*"):
        s = (r.get("elapsed_ms") or 0) / 1000
        if r.get("unit") and r.get("ts"):
            chat.add(r["unit"])
            out.append([r["ts"] - s, r["unit"], max(.1, s - (r.get("queue_ms") or 0) / 1000) if r.get("outcome") == "ok" else None, r.get("outcome"), "chat"])
    for r in lines("decisions-*.jsonl*"):
        q = r.get("request") or {}
        i, d = q.get("request_id"), r.get("decision")
        if d not in ("grant", "defer") or not i or i in node or q.get("owner") == "supervisor-lab":
            continue
        a = asked.setdefault(i, [r["ts"], None, False])
        a[0] = min(a[0], r["ts"]); a[1] = a[1] or unit_of(r); a[2] |= d == "grant"
    out += [[t, u, None, "granted" if g else "deferred", "broker"] for t, u, g in asked.values() if u and u not in chat]
    for x in sorted(out, key=lambda x: x[0]):
        print(json.dumps(x))


if __name__ == "__main__":
    main(sys.argv[1])
