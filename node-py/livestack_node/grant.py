"""What a worker says when the cards Harmony granted cannot hold its load."""
from __future__ import annotations


class GrantTooSmall(RuntimeError):
    """A load refused because the granted cards cannot hold it.

    ``needs`` is the room the load needs in all, as a footprint
    (``{"vram_bytes": n}``). The worker's facade answers it as HTTP 507 with
    ``detail.needs``, and the process node that declared the unit raises the
    unit's footprint to it, so the broker plans the next grant for the real
    need instead of granting the same split again (xc-tower-ubuntu
    2026-12-02: FLUX.2 depth declared 38 GB and needed ~43 GB, and was granted
    a split it could not use seven times in one night)."""

    def __init__(self, message: str, needs):
        super().__init__(message)
        self.needs = {k: int(v) for k, v in dict(needs).items()}
