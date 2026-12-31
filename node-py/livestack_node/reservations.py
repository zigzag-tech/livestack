"""The host broker's reservation ledger: what each card holds, by whom, from grant to release.

YakGrid used to plan from a snapshot: read free memory, decide, and load later
against whatever the card held by then. Every failure of 2026-12-02 on
xc-tower-ubuntu had that shape -- a unit still counted resident after it left, a
card filling between the grant and the load, a FLUX split granted 34.2 GB for a
36.4 GB transformer and found out ten minutes into the load. The ledger is the
broker's own account instead, kept across plans:

* a **reservation** is made when a load is dispatched: the grant's bytes on each
  card (``Load.budget`` / ``budgets``), held until the unit is resident
  (`HostBroker._in_flight` carries it to the planner as ``Placement.reserved``);
* an **eviction** stays on the card as ``releasing`` until the memory is seen to
  come back (or ``release_timeout_s`` passes, which is a discrepancy event): the
  next plan does not spend bytes a dying process still holds;
* memory no entry explains is a **foreign tenant**, never free. While a card is
  measured, the planner reconciles it from the reading (`_World.foreign`); the
  ledger remembers the last figure, so a card that stops being measured does not
  turn its foreign tenant into free room;
* a load **commits** against its reservation before it is dispatched
  (`HostBroker._commit`): the cards must show the bytes free, or the load is not
  started and its grant becomes a deferral the requester can ask again within its
  budget -- at grant time, not after a ten-minute load.

Measured free memory only reconciles the ledger: it finds memory the ledger does
not explain, and every disagreement beyond ``tolerance_bytes`` is recorded as a
discrepancy event (``events``, served at ``GET /yakgrid/ledger``).
"""
from __future__ import annotations

import collections
import json
import os
import threading
import time
from typing import Dict, Mapping, Optional, Tuple

Res = Dict[str, float]

RELEASE_TIMEOUT_S = float(os.environ.get("LIVESTACK_RELEASE_TIMEOUT_S", "120"))
TOLERANCE_BYTES = float(os.environ.get("LIVESTACK_LEDGER_TOLERANCE_BYTES", str(512 << 20)))


def _vram(res: Optional[Mapping[str, float]]) -> float:
    return float((res or {}).get("vram_bytes", 0.0) or 0.0)


class ReservationLedger:
    def __init__(self, *, release_timeout_s: float = RELEASE_TIMEOUT_S,
                 tolerance_bytes: float = TOLERANCE_BYTES, log=print,
                 load_times_path: Optional[str] = None):
        self.release_timeout_s = release_timeout_s
        self.tolerance_bytes = tolerance_bytes
        self._log = log
        self._lock = threading.Lock()
        # (kind, device) -> bytes reserved for a load still arriving
        self.reserved: Dict[Tuple[str, str], Res] = {}
        # (kind, device) -> {"bytes": Res, "at": t}: an eviction not yet seen released
        self.releasing: Dict[Tuple[str, str], dict] = {}
        # lease id -> a job sharing its card: {"device", "owner", "bytes": Res, "expires_at"}
        self.shared: Dict[str, dict] = {}
        # device -> last foreign figure (vram) the reading revealed
        self.foreign: Dict[str, float] = {}
        # kind -> seconds its loads took (dispatch to resident), EWMA
        self.load_s: Dict[str, float] = {}
        # Measured load times are the one part of the ledger a restart cannot
        # re-measure at once (the next load of each unit), so they are kept on disk.
        # Everything else is rebuilt from what nodes report and cards read:
        # foreign tenants and unreleased evictions from the first reading (both
        # are memory nothing explains, never free), loads in flight from nodes
        # that say they are loading (`HostBroker` adopts them).
        self.load_times_path = load_times_path
        if load_times_path:
            try:
                with open(load_times_path) as fh:
                    self.load_s = {str(k): float(v) for k, v in json.load(fh).items()
                                   if float(v) > 0}
            except (OSError, ValueError, TypeError, AttributeError):
                self.load_s = {}
        self.events = collections.deque(maxlen=200)

    # -- events ---------------------------------------------------------------
    def event(self, kind: str, device: str, detail: str, **data) -> None:
        row = {"at": time.time(), "type": kind, "device": device, "detail": detail, **data}
        self.events.append(row)
        self._log(f"[ledger] {kind} {device}: {detail}")

    # -- reservations -----------------------------------------------------------
    def reserve(self, kind: str, device: str, res: Mapping[str, float]) -> None:
        with self._lock:
            self.reserved[(kind, device)] = {k: float(v) for k, v in dict(res or {}).items()
                                             if k == "vram_bytes"}

    def unreserve(self, kind: str, device: str) -> None:
        with self._lock:
            self.reserved.pop((kind, device), None)

    def arrived(self, kind: str, device: str, took_s: float) -> None:
        """A reserved load became resident: its charge is now what it occupies."""
        with self._lock:
            self.reserved.pop((kind, device), None)
            if took_s > 0:
                prev = self.load_s.get(kind)
                self.load_s[kind] = took_s if prev is None else 0.5 * prev + 0.5 * took_s
                self._save_load_times()

    def _save_load_times(self) -> None:
        if not self.load_times_path:
            return
        try:
            tmp = self.load_times_path + ".tmp"
            os.makedirs(os.path.dirname(self.load_times_path) or ".", exist_ok=True)
            with open(tmp, "w") as fh:
                json.dump(self.load_s, fh)
            os.replace(tmp, self.load_times_path)
        except OSError as e:
            self._log(f"[ledger] could not keep load times: {e}")

    # -- evictions --------------------------------------------------------------
    def release(self, kind: str, device: str, res: Mapping[str, float], now: float) -> None:
        with self._lock:
            self.reserved.pop((kind, device), None)
            if _vram(res) > 0:
                self.releasing[(kind, device)] = {"bytes": {"vram_bytes": _vram(res)}, "at": now}

    def unrelease(self, kind: str, device: str) -> None:
        """The eviction did not happen (the node refused it): nothing is being released."""
        with self._lock:
            self.releasing.pop((kind, device), None)

    # -- small jobs beside a resident model -------------------------------------
    def share(self, lease_id: str, device: str, owner: str, res: Mapping[str, float],
              expires_at: float) -> None:
        """A program holds ``res`` on ``device`` without owning the card. No plan spends
        those bytes until it is dropped or stops renewing; what it still holds after that
        reads as foreign memory, never as free."""
        with self._lock:
            self.shared[lease_id] = {"device": device, "owner": owner,
                                     "bytes": {"vram_bytes": _vram(res)}, "expires_at": expires_at}

    def renew_share(self, lease_id: str, expires_at: float, now: float) -> bool:
        with self._lock:
            row = self.shared.get(lease_id)
            if row is None or row["expires_at"] <= now:
                return False
            row["expires_at"] = expires_at
            return True

    def unshare(self, lease_id: str) -> bool:
        with self._lock:
            return self.shared.pop(lease_id, None) is not None

    def shares_on(self, device: str, now: float) -> list:
        """The live shared jobs on ``device``; lapsed ones are dropped first."""
        with self._lock:
            for key in [k for k, e in self.shared.items() if e["expires_at"] <= now]:
                del self.shared[key]
            return [{"owner": e["owner"], **e["bytes"]} for e in self.shared.values()
                    if e["device"] == device]

    # -- reconciliation ---------------------------------------------------------
    def reconcile(self, device: str, capacity: Optional[Mapping[str, float]],
                  measured_free: Optional[Mapping[str, float]], explained: float,
                  resident_kinds, now: float) -> None:
        """Square the ledger with a reading of ``device``.

        ``explained`` is what the plan's placements hold there (arriving loads at
        their reservation). An eviction is released once its unit is gone from
        the node's report and the card no longer holds memory only it explains
        (an unmeasured card: on the report alone);
        past ``release_timeout_s`` it is dropped as a discrepancy (what it kept
        shows up as foreign). The foreign figure is what nothing explains."""
        explained += sum(_vram(e) for e in self.shares_on(device, now))
        with self._lock:
            mine = [(key, e) for key, e in self.releasing.items() if key[1] == device]
            cap = _vram(capacity)
            free = _vram(measured_free) if measured_free else None
            used = (cap - free) if (free is not None and cap > 0) else None
            for key, e in mine:
                held_by_others = sum(_vram(o["bytes"]) for k2, o in mine if k2 != key
                                     and k2 in self.releasing)
                gone = key[0] not in resident_kinds
                # Measured: released when the memory is back. Unmeasured: the node's
                # word that the unit is gone is all there is to go on.
                if gone and (used is None
                             or used <= explained + held_by_others + self.tolerance_bytes):
                    self.releasing.pop(key, None)
                elif now - e["at"] > self.release_timeout_s:
                    self.releasing.pop(key, None)
                    self.event("eviction_not_released", device,
                               f"{key[0]} evicted {now - e['at']:.0f}s ago still holds memory "
                               f"(unit {'gone' if gone else 'still reported'}); counted foreign",
                               unit=key[0])
            if used is None:
                return
            releasing = sum(_vram(e["bytes"]) for key, e in self.releasing.items()
                            if key[1] == device)
            foreign = max(0.0, used - explained - releasing)
            last = self.foreign.get(device, 0.0)
            if abs(foreign - last) > self.tolerance_bytes:
                self.event("foreign_tenant", device,
                           f"{foreign / 2**30:.2f} GiB held by nothing YakGrid placed "
                           f"(was {last / 2**30:.2f} GiB)", bytes=foreign)
            self.foreign[device] = foreign

    def held(self, device: str, measured: bool) -> Res:
        """Bytes on ``device`` the plan must not spend that it does not place: evictions not
        yet released, jobs sharing the card, and, while it is unmeasured, its last foreign figure."""
        with self._lock:
            total = sum(_vram(e["bytes"]) for key, e in self.releasing.items() if key[1] == device)
            total += sum(_vram(e["bytes"]) for e in self.shared.values() if e["device"] == device)
            if not measured:
                total += self.foreign.get(device, 0.0)
        return {"vram_bytes": total} if total > 0 else {}

    def view(self) -> dict:
        with self._lock:
            return {
                "reserved": [{"unit": k, "device": d, **v} for (k, d), v in self.reserved.items()],
                "releasing": [{"unit": k, "device": d, "since": e["at"], **e["bytes"]}
                              for (k, d), e in self.releasing.items()],
                "shared": [{"lease_id": k, "device": e["device"], "owner": e["owner"], **e["bytes"]}
                           for k, e in self.shared.items()],
                "foreign": dict(self.foreign),
                "load_s": dict(self.load_s),
                "events": list(self.events),
            }
