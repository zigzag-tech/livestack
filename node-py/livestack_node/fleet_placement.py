"""Where a catalog unit COULD be placed in the fleet, DRY RUN (fleet placement increment 3).

Ranks the hosts in the fleet's capacity adverts for one unit of the catalog and says why
each host can or cannot take it. Nothing is placed: there is no placement intent yet, and
no host can be asked to start a unit it does not serve. The ranking exists so its choices
can be read, and argued with, before anything acts on them.

Cost, in seconds (lower is better):
* a host that already serves the unit has its weights: no fetch. Any other host does not
  fit (no node there runs the unit); its row says it has room and what it would cost with
  a fetch (`FETCH_S` until the weight cache measures it);
* its load time (the host's measured `load_s` for the unit when known, else `LOAD_S`);
* evictions: a host fits the unit in what is FREE now, or it is refused here (a dry run
  does not ask a host's planner what it would evict);
* distance: the measured link from the broker ranking to that host, when known.
A host is refused, with the reason, when it runs no engine the unit needs, has no card
layout with room for the unit's figure for that layout, or lacks the host RAM. A card kept
for someone (a live exclusive lease, or the fleet reservations file) is never room: a host
whose every card is kept says `room: false`, `why_not: reserved_for_<owner>`.
"""
from __future__ import annotations

import json
import os
from typing import Dict, List, Mapping, Optional

FETCH_S = 600.0       # an unmeasured fetch of a model's weights over the mesh
LOAD_S = 300.0        # an unmeasured load


def _vram(res: Optional[Mapping]) -> float:
    return float((res or {}).get("vram_bytes", 0.0) or 0.0)


def _need(row: Mapping, cards: int) -> float:
    by = (row.get("footprint_by_cards") or {}).get(str(cards))
    return _vram(by) if by else _vram(row.get("footprint"))


def load_reservations() -> Dict[str, str]:
    """Cards reserved for someone's on-demand or exclusive work, fleet-wide: device id ->
    owner, from `LIVESTACK_FLEET_RESERVATIONS_FILE` (default
    /etc/livestack/fleet-reservations.json, `{"<device>": {"owner": "<who>", ...}}`), the
    same file on every host. Read on each ranking; a missing or unreadable file is none."""
    path = os.environ.get("LIVESTACK_FLEET_RESERVATIONS_FILE", "/etc/livestack/fleet-reservations.json")
    try:
        with open(path) as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return {}
    return {str(dev): str((v or {}).get("owner") or "unknown") for dev, v in (doc or {}).items()
            if isinstance(v, dict)}


def _reserved_for(card: Mapping, reservations: Mapping[str, str]) -> Optional[str]:
    """Whose work a card is kept for, or None. A card under a live exclusive lease is its
    holder's; a card in the fleet reservations is its owner's even between that owner's
    runs. Placement never counts either as room: the node there may still serve when the
    owner asks it directly (fleet policy: respect speech and training reservations)."""
    if card.get("leased") not in (None, "shared"):
        return str(card.get("leased_by") or "exclusive_lease")
    return reservations.get(card.get("device"))


def rank(row: Mapping, adverts: List[Mapping], link_ms: Optional[Mapping[str, float]] = None,
         reservations: Optional[Mapping[str, str]] = None) -> List[dict]:
    """Every host in ``adverts`` for catalog ``row``: fits or not, why, layout, cost.
    ``reservations`` (device -> owner) are cards kept for someone; see `_reserved_for`."""
    reservations = reservations or {}
    engine = (row.get("identity") or {}).get("engine") or ""
    serving = {v.get("host") for v in (row.get("served_by") or {}).values()}
    ram_need = float((row.get("footprint") or {}).get("ram_bytes", 0.0) or 0.0)
    max_cards = int(row.get("max_devices") or 1)
    out = []
    for ad in adverts:
        host = ad.get("host")
        entry = {"host": host, "fits": False, "serves_now": host in serving}
        if engine and engine not in (ad.get("engines") or []):
            entry["why_not"] = f"runs no {engine} engine"
            out.append(entry)
            continue
        owners = {}
        for c in ad.get("cards") or []:
            who = _reserved_for(c, reservations)
            if who:
                owners[c["device"]] = who
        broken = {c["device"]: str(ad.get("out") or c["out"]) for c in ad.get("cards") or [] if ad.get("out") or c.get("out")}
        open_cards = [c for c in ad.get("cards") or [] if c["device"] not in owners and c["device"] not in broken]
        if broken and not open_cards:
            entry["why_not"] = "; ".join(sorted(f"{d}: {why}" for d, why in broken.items()))
            out.append(entry)
            continue
        if owners and not open_cards:
            # Every card here is kept for someone's on-demand or exclusive work.
            entry.update(room=False, reserved=owners,
                         why_not=" ".join(sorted({f"reserved_for_{w}" for w in owners.values()})))
            out.append(entry)
            continue
        names = set(row.get("names") or [])
        resident = [c["device"] for c in open_cards if names & set(c.get("residents") or [])]
        if resident:
            # Already there: nothing to fetch, load or evict.
            entry.update(fits=True, resident=True, devices=resident, cards=len(resident),
                         cost_s=0.0, terms={"fetch_s": 0.0, "load_s": 0.0, "distance_s": 0.0})
            out.append(entry)
            continue
        cards = sorted(open_cards,
                       key=lambda c: -_vram(c.get("free")))
        if not cards:
            entry["why_not"] = "advertises no card its broker places on"
            out.append(entry)
            continue
        layout = None
        for k in range(1, min(max_cards, len(cards)) + 1):
            need = _need(row, k)
            free = sum(_vram(c.get("free")) for c in cards[:k])
            if need and free >= need:
                layout = (k, need, [c["device"] for c in cards[:k]])
                break
        if layout is None:
            best = max(sum(_vram(c.get("free")) for c in cards[:k])
                       for k in range(1, min(max_cards, len(cards)) + 1))
            def says(k):
                measured = (row.get("footprint_by_cards") or {}).get(str(k))
                return f"{_need(row, k) / 1e9:.1f} GB ({k} card{'s' if k > 1 else ''}{'' if measured else ', unmeasured'})"
            entry["why_not"] = (f"{best / 1e9:.1f} GB free on its best layout, the unit needs "
                                + " / ".join(says(k) for k in range(1, max_cards + 1))
                                + "; evicting is not asked in a dry run")
            out.append(entry)
            continue
        ram_free = sum(float(v.get("ram_bytes", 0.0)) for v in (ad.get("hosts") or {}).values())
        if ram_need and ram_free < ram_need:
            entry["why_not"] = f"{ram_free / 1e9:.1f} GB host RAM free of {ram_need / 1e9:.1f} GB"
            out.append(entry)
            continue
        k, need, devices = layout
        # The advert's weight cache (OpenSpec 3.2): a node here may serve the unit while its
        # weights are gone (reaped, never copied); that host is fetched to, not placed on.
        listed = {w.get("unit_id"): w for w in ad.get("weights") or []}
        mine = listed.get(row.get("unit_id"))
        missing = bool(mine and not mine.get("present"))
        fetch = 0.0 if host in serving and not missing else FETCH_S
        measured = ad.get("load_s") or {}
        load = next((float(measured[n]) for n in row.get("names") or [] if n in measured), LOAD_S)
        dist = float((link_ms or {}).get(host, 0.0)) / 1000.0
        entry.update(fits=True, cards=k, devices=devices, need_bytes=need,
                     cost_s=round(fetch + load + dist, 1),
                     terms={"fetch_s": fetch, "load_s": load, "distance_s": round(dist, 3)})
        if host not in serving:
            # Room is not a place to run it. No node there serves the unit, and nothing yet
            # starts one: a placement intent on that host is refused. A 2026-12-03 dry run
            # ranked xc-mac-studio's MLX card first for CUDA perception units, because a
            # process unit names no engine to refuse on. The cost stays, for when weights
            # are fetched and a node started there by hand.
            entry.update(fits=False, room=True,
                         why_not=f"has room ({k} card{'s' if k > 1 else ''}) but serves no node "
                                 f"for it; fetch its weights and start one there first")
        if missing and entry.get("fits"):
            entry.update(weights_missing=True, weights_from=sorted(
                a.get("host") for a in adverts
                if any(w.get("unit_id") == row.get("unit_id") and w.get("present")
                       for w in a.get("weights") or [])))
        out.append(entry)
    out.sort(key=lambda e: (not e["fits"], e.get("cost_s", 0.0), str(e["host"])))
    return out
