"""own_sends.py -- a router's view of a node, corrected by what it sent itself.

A node's load reaches a router 5-20 s old (it is sampled, then the view is cached), and
an LLM call lasts about as long. So a router that trusts the view sends a burst to one
server: on 2026-12-10 34 of 463 Overlord calls waited over 1 s for a slot, and in 30 of
them the view did not show the server full. Most of what stood in the way was the same
router's own earlier calls, which it can simply count (openspec llm-prefix-affinity,
model variant `no_local_count`).

The node says when it sampled (`load.measured_at`). The correction is what this router
has running there now, less what it had running then: sends the sample missed are added,
answers that arrived since are taken off. Other routers' sends stay unknown.
"""
from __future__ import annotations

import copy
import heapq
import threading
import time

from livestack_node.fleet_rank import finish_estimate
from unit_queue import occupied_until

# An entry is dropped this long after it was due to end, so a caller that vanished
# between our send and our answer can never hold a phantom slot.
GRACE_S = 30.0
# Ended sends are kept this long, for samples taken while they ran.
KEEP_ENDED_S = 120.0


def _base(peer) -> str:
    return str(peer or "").removesuffix("/livestack").rstrip("/")


class OwnSends:
    def __init__(self, clock=time.time):
        self._clock, self._lock = clock, threading.Lock()
        self._rows: "list[dict]" = []

    def begin(self, target: str, tokens: int, timeout_s: float, *, single_classifier=False) -> dict:
        now = self._clock()
        row = {"target": _base(target), "tokens": tokens, "start": now, "end": None,
               "single_classifier": single_classifier and tokens == 1,
               "expires": now + timeout_s + GRACE_S}
        with self._lock:
            self._rows = [r for r in self._rows if (r["end"] is None and now < r["expires"])
                          or (r["end"] is not None and now - r["end"] < KEEP_ENDED_S)]
            self._rows.append(row)
        return row

    def end(self, row: dict) -> None:
        with self._lock:
            if row["end"] is None:
                row["end"] = self._clock()

    def moved(self, row: dict, target: str) -> None:
        """A refused first try was answered by another target."""
        with self._lock:
            row["target"] = _base(target)

    def correct(self, view: dict) -> dict:
        """`view` with every LLM node's queue as it should be now. The cached view is
        never changed; a node this router sent nothing to, or whose sample has no time,
        is left exactly as reported."""
        now = self._clock()
        with self._lock:
            rows = [dict(r) for r in self._rows if now < r["expires"]]
        if not rows:
            return view
        out = None
        for host_id, host in (view.get("hosts") or {}).items():
            for i, node in enumerate(host.get("nodes") or []):
                at = (node.get("load") or {}).get("measured_at")
                mine = [r for r in rows if r["target"] == _base(node.get("peer"))]
                if not mine or not isinstance(at, (int, float)) or "llm" not in (node.get("kinds") or []):
                    continue
                running = [r for r in mine if r["end"] is None]
                seen = [r for r in mine if r["start"] <= at and (r["end"] is None or r["end"] > at)]
                delta = len(running) - len(seen)
                if not delta:
                    continue
                if out is None:
                    out = {**view, "hosts": dict(view["hosts"])}
                if out["hosts"][host_id] is host:
                    out["hosts"][host_id] = {**host, "nodes": list(host["nodes"])}
                out["hosts"][host_id]["nodes"][i] = _corrected(node, delta, running or seen, now)
        return out or view


def _corrected(node: dict, delta: int, mine: "list[dict]", now: float) -> dict:
    node = copy.deepcopy(node)
    load = node["load"]
    if isinstance(load.get("in_flight"), (int, float)):
        load["in_flight"] = max(0, load["in_flight"] + delta)
    resident = {u.get("kind") for u in node.get("units") or [] if isinstance(u, dict) and u.get("resident")}
    for name, unit in ((node.get("inventory") or {}).get("units") or {}).items():
        q = unit.get("queue") if isinstance(unit, dict) else None
        cap = (q or {}).get("max_concurrent")
        if name not in resident or not isinstance(cap, int) or cap < 1:
            continue
        was = (q.get("in_flight") or 0) + (q.get("waiting") or 0)
        total = max(0, was + delta)
        q["in_flight"], q["waiting"] = min(total, cap), max(0, total - cap)
        # Ours are priced the way the node prices its own (server.py `_service_estimate`):
        # the answer's token bound at the unit's decode rate. Another unit for them would
        # make the two incomparable.
        rate = ((unit.get("llm") or {}).get("decode_tok_s") or {}).get("value")
        # Only a one-question classification can use that cohort.
        classifier_s = None
        if any(r["single_classifier"] for r in mine):
            estimate = finish_estimate(unit, 1, False, now, single_classifier=True)
            if estimate and "classifier_samples" in estimate:
                classifier_s = estimate["estimated_service_s"]
        price = []
        for row in mine:
            if row["single_classifier"] and classifier_s is not None:
                price.append(classifier_s)
            else:
                price.append(row["tokens"] / rate if rate else q.get("estimated_service_s") or 0.0)
        mean = sum(price) / len(price)
        if total < cap:
            wait = 0.0
        elif was < cap:
            # The sample saw a free slot: lay our calls on the slots in the order they were
            # sent, as the node's own estimate does (unit_queue.py `_estimate`).
            others = max(0, total - len(mine))
            lanes = [now + mean] * min(others, cap) + [0.0] * max(0, cap - others)
            heapq.heapify(lanes)
            for p, r in sorted(zip(price, mine), key=lambda x: x[1]["start"]):
                start = max(lanes[0], r["start"])
                heapq.heapreplace(lanes, occupied_until(now, start, start + p))
            wait = max(0.0, lanes[0] - now)
        else:                   # it was full already: the line got longer, or shorter
            wait = max(0.0, (q.get("estimated_wait_s") or 0.0) + delta * mean / cap)
        q["estimated_wait_s"] = round(wait, 3)
    return node
