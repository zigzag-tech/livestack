"""Raw GPU time, asked for by NEED: which card in the fleet should this job take?

A caller that runs its own program (training, an experiment) used to name a card
(`exclusive_run --device-id zz-whitby/298bce32`), so Harmony could say yes or no but never
"not there". On 2026-12-19 such a run took the card that served every classifier call,
while other cards were never considered. Here the caller states what the job needs and
this ranks the cards. Pure: adverts and host facts in, every card out with a verdict.

Order among cards that can take the job: one reserved for this owner; one that needs no
eviction; one whose evicted models stay resident on another host's unleased card. A model's only
resident copy is never evicted for a raw job: it is in use, or it unloads by itself at its
idle timeout, so the job waits. Ties go to the tightest fit, which leaves the
larger cards for larger jobs.

A job may offer to SHARE its card (``share``): it takes only its own memory, beside whatever
is resident, and nothing is evicted. An idle card still comes first, then one whose models are
idle, then one with a model at work, which slows a job that measures time.

Absence is never a pass: a need the host did not report on refuses that host by name.
"""
from __future__ import annotations

from typing import Dict, List, Mapping, Optional

GIB = 2 ** 30
_NUMBERS = ("vram_gib", "ram_gib", "disk_gib", "cpus")
_TEXT = ("os", "arch")
NEED_KEYS = frozenset(_NUMBERS + _TEXT + ("paths",))


def validate(need, gpu: bool = True) -> dict:
    """The need, checked; `gpu=False` is `host_run`'s, which names no VRAM. Unknown keys are refused: a misspelt requirement must not be ignored."""
    if not isinstance(need, Mapping) or set(need) - NEED_KEYS:
        raise ValueError(f"need takes only {', '.join(sorted(NEED_KEYS))}")
    out = {"os": "linux"}
    for key in _NUMBERS:
        value = need.get(key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < 1e6:
            raise ValueError(f"{key} must be a positive number")
        out[key] = float(value)
    if not gpu and "vram_gib" in out:
        raise ValueError("a host run takes no vram_gib: use gpu_run")
    if gpu and "vram_gib" not in out:
        raise ValueError("vram_gib is required")
    for key in _TEXT:
        if need.get(key) is not None:
            if not isinstance(need[key], str) or not need[key]:
                raise ValueError(f"{key} must be a non-empty string")
            out[key] = need[key].lower()
    paths = need.get("paths") or []
    if (not isinstance(paths, list) or len(paths) > 16
            or any(not isinstance(p, str) or not p.startswith(("/", "~/")) for p in paths)):
        raise ValueError("paths must be at most 16 absolute or ~/ paths")
    out["paths"] = list(paths)
    return out


def _vram(res: Optional[Mapping]) -> Optional[float]:
    value = (res or {}).get("vram_bytes")
    return None if value is None else float(value)


def _host_refusal(need: Mapping, ram: Optional[float], facts: Optional[Mapping]) -> Optional[str]:
    facts = facts or {}
    for key in _TEXT:
        if key not in need:
            continue
        if facts.get(key) is None:
            return f"host does not report its {key}"
        if facts[key] != need[key]:
            return f"{key} is {facts[key]}, the job needs {need[key]}"
    for key, have, scale in (("ram_gib", ram, GIB), ("disk_gib", facts.get("disk_free_bytes"), GIB),
                             ("cpus", facts.get("cpus"), 1)):
        if key not in need:
            continue
        if have is None:
            return f"host does not report {key[:-4] if key.endswith('_gib') else key}"
        if have / scale < need[key]:
            return f"{have / scale:.1f} {key} available, the job needs {need[key]:g}"
    present = facts.get("paths") or {}
    for path in need.get("paths") or []:
        if not present.get(path):
            return f"path {path} is not there" if path in present else f"host does not report path {path}"
    return None


def rank(need: Mapping, adverts: List[Mapping], facts: Mapping[str, Mapping], owner: str,
         reservations: Optional[Mapping[str, str]] = None, share: bool = False,
         capability: Optional[str] = None) -> List[dict]:
    """Every card in ``adverts``, best first. ``facts`` is host -> what `host_facts` returned.
    With ``share``, a host whose release can share a card says so (row ``share``); on any other
    the job still takes the whole card, and one with models on it comes last. A card that failed
    ``capability`` is no room; one never tried is marked ``prove`` and follows its proved equals."""
    reservations = reservations or {}
    cards: Dict[str, tuple] = {}
    for ad in adverts:
        for card in ad.get("cards") or []:
            # A card out of service is a row with its reason, and holds no copy of anything.
            # A host's own advert outranks another broker's copy of the same card.
            if card["device"] not in cards or card.get("host") == ad.get("host"):
                cards[card["device"]] = (ad, card)
    copies: Dict[str, set] = {}
    for device, (_ad, card) in cards.items():
        if card.get("leased") in (None, "shared") and not card.get("out"):
            for kind in card.get("residents") or []:
                # By HOST: one unit split over a host's two cards (FLUX depth) is one copy.
                copies.setdefault(kind, set()).add(card.get("host"))
    want = need["vram_gib"] * GIB
    out = []
    unproved = set()
    for device, (ad, card) in cards.items():
        host = card.get("host")
        row = {"device": device, "host": host, "fits": False, "evicts": []}
        out.append(row)
        broken = card.get("out") or ad.get("out")
        if broken:
            row.update(why_not=str(broken), out=True, **({"waits": True} if card.get("returns") else {}))
            continue
        kept = reservations.get(device)
        capacity, free = _vram(card.get("capacity")), _vram(card.get("measured_free"))
        ram = ((ad.get("hosts") or {}).get(host) or {}).get("ram_bytes")
        # A host advert gives unpromised RAM right now. Check permanent
        # constraints first, so a missing dataset never becomes a wait.
        static = {k: v for k, v in need.items() if k != "ram_gib"}
        refusal = _host_refusal(static, ram, facts.get(host))
        able = (facts.get(host) or {}).get("capabilities")
        state = ((able or {}).get(capability) or {}).get(device.rsplit("/", 1)[-1])
        if capability and state is None:
            unproved.add(device)
        if refusal:
            row["why_not"] = refusal
        elif capability and able is None:
            row["why_not"] = f"host cannot report whether {capability} works there"
        elif capability and state == "failed":
            row.update(why_not=f"failed its {capability} proof within the last hour", waits=True)
        elif not ((facts.get(host) or {}).get("gpus") or {}).get(device.rsplit("/", 1)[-1]):
            # The program must see its own card only; a card nobody can point it at is no room.
            row["why_not"] = "host does not report which GPU this card is"
        elif capacity is None or free is None:
            row["why_not"] = "card memory is not measured"
        elif capacity < want:
            row["why_not"] = f"{capacity / GIB:.1f} GiB card, the job needs {need['vram_gib']:g}"
        elif kept and kept != owner:
            row["why_not"] = f"reserved for {kept}"
        elif "ram_gib" in need and (ram is None or ram < need["ram_gib"] * GIB):
            row["why_not"] = _host_refusal(need, ram, facts.get(host))
            total = facts[host].get("ram_total_bytes")
            reserve = ((ad.get("host_reserve") or {}).get(host) or {}).get("ram_bytes", 0)
            if total is not None and total - reserve < need["ram_gib"] * GIB:
                row["why_not"] += f" (at most {(total-reserve)/GIB:.1f} GiB after host reserve)"
            elif ram is not None:
                row["waits"] = True
        elif card.get("leased") not in (None, "shared"):
            row.update(why_not=f"leased by {card.get('leased_by') or 'another job'}", waits=True)
        elif share and (facts.get(host) or {}).get("shares_cards"):
            ledger = _vram(card.get("free"))
            room = free if ledger is None else min(free, ledger)
            if room < want:
                row.update(why_not=f"{max(room, 0) / GIB:.1f} GiB free beside {', '.join(card.get('residents') or []) or 'other work'}, "
                                   f"the job needs {need['vram_gib']:g}", waits=True)
                continue
            busy, beside = list(card.get("busy") or []), len(card.get("shared") or [])
            row.update(fits=True, share=True, busy=busy,
                       tier=0 if kept == owner else 1 if not card.get("residents") and not beside else 2 if not busy and not beside else 3,
                       cuda_visible=facts[host]["gpus"][device.rsplit("/", 1)[-1]],
                       spare_gib=round((capacity - want) / GIB, 1))
        elif card.get("busy_residents"):
            # Admission waits on busy tenants even when it needs no eviction.
            # Replan without opening a drain until a snapshot reports idle.
            row.update(why_not=f"busy residents: {', '.join(card['busy_residents'])}", waits=True)
        else:
            evicts = sorted(card.get("residents") or []) if free < want else []
            placed = _vram(card.get("placed")) or 0.0
            if free + placed < want:
                row.update(why_not=(f"{free / GIB:.1f} GiB free and {placed / GIB:.1f} GiB evictable, "
                                    f"the job needs {need['vram_gib']:g}"), waits=True)
                continue
            last = [k for k in evicts if len(copies.get(k, ())) < 2]
            if last:
                row.update(why_not=f"holds the fleet's only resident {', '.join(last)}", waits=True)
                continue
            tier = 0 if kept == owner else 1 if not evicts else 2
            if share and card.get("residents"):
                tier = 4
            row.update(fits=True, evicts=evicts, tier=tier,
                       cuda_visible=facts[host]["gpus"][device.rsplit("/", 1)[-1]],
                       spare_gib=round((capacity - want) / GIB, 1))
    for row in out:
        if row["fits"] and row["device"] in unproved:
            row["prove"] = True
    out.sort(key=lambda r: (not r["fits"], r.get("tier", 9), r.get("prove", False), len(r["evicts"]),
                            r.get("spare_gib", 0.0), r["device"]))
    return out


def _gpus() -> dict:
    """Card id suffix -> CUDA device name on this host. The suffix is the one `facade.resolve_device_id`
    gives a card: sha256 of the UUID as torch reports it, without its `GPU-` prefix."""
    import hashlib
    from .meters import bounded_run
    try:
        _status, out, _err = bounded_run(["nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader"], timeout=10)
    except OSError:
        return {}
    uuids = [line.strip() for line in out.splitlines() if line.strip().startswith("GPU-")]
    return {hashlib.sha256(u[4:].encode()).hexdigest()[:8]: u for u in uuids}


def host_facts(paths=(), gpus=None) -> dict:
    """What THIS host can say about itself. Read now; a fact it cannot read is absent.
    ``gpus``: the cards the caller already knows (`hostd`), instead of asking the driver."""
    import os
    import platform
    import shutil
    import sys
    from .capabilities import known
    from .meters import host_mem
    home = os.path.expanduser("~")
    return {"os": platform.system().lower(), "arch": platform.machine().lower(),
            "ram_total_bytes": (host_mem() or {}).get("total_bytes"),
            "cpus": os.cpu_count(), "gpus": _gpus() if gpus is None else gpus, "disk_free_bytes": shutil.disk_usage(home).free,
            "paths": {p: os.path.exists(os.path.expanduser(p)) for p in paths},
            "capabilities": known(),    # what its cards were seen to do
            "shares_cards": True,       # this release has `fenced_exclusive_run --shared`
            # How to start a program under this broker's own livestack release.
            "runner": {"python": sys.executable,
                       "pythonpath": os.path.dirname(os.path.dirname(os.path.abspath(__file__)))}}
