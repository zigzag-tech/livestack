"""Card-agnostic installations of managed workers.

A managed worker (polytts's owned speech jobs, the TTS and music job workers) used to be
installed against one card: its config named the physical card (`cudaVisibleDevice`, a GPU
UUID) and its Harmony device id (`deviceId`), the worker refused any other card, and the
installation digest covered both. On a host with two identical cards the planner could then
never place it on the other one: xc-tower-ubuntu 2026-12-04, drama3 waited behind flash_next
on GPU1 while GPU0 sat empty, and offering it GPU0 made its worker refuse to start ("Actual
physical CUDA device differs from installed configuration").

An installation is card-agnostic when its config says `"cudaVisibleDevice": "assigned"`. The
card is then the one Harmony's process node assigns when it starts the worker
(`CUDA_VISIBLE_DEVICES`, exactly one card), and the installation digest covers everything in
the config except the device identity (`DEVICE_FIELDS`), so the same installation verifies on
any card. A config that names a card keeps the old, pinned behaviour.
"""
from __future__ import annotations

import hashlib
import json
from typing import Mapping, Optional

ASSIGNED = "assigned"
# Device identity: what may differ between two cards running the same installation.
DEVICE_FIELDS = ("cudaVisibleDevice", "deviceId")
DIGEST_FIELD = "installationDigest"


def installation_digest(config: Mapping) -> str:
    """sha256 of the config without its device identity and without the digest itself."""
    body = {k: v for k, v in config.items() if k not in DEVICE_FIELDS and k != DIGEST_FIELD}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()


# What Harmony's own revision changes in a source identity without changing what produces a
# take (tts/jobs.py already lets retained history cross exactly these two).
HARMONY_ONLY_SOURCE = ("harmonyCommit", "runtimeAssetArchiveSha256")
# Set by the process node in the config it materializes for one start of a card-agnostic
# installation (process_node `assigned_worker_config`): the installation digest it came from.
ASSIGNED_FROM = "assignedFrom"


def configuration_sha256(config: Mapping) -> str:
    """The configuration a job receipt names its producer by. Pinned: the whole config, as
    before. Card-agnostic (a template saying "assigned", or a config the process node
    materialized from one for the card it assigned): everything but the device identity and
    Harmony's own revision, so the same installation on two cards, two hosts, or after a
    Harmony upgrade is ONE producer and its takes are the same takes (histo's voice stage keys
    cached takes by this and refuses to mix producers)."""
    if config.get("cudaVisibleDevice") == ASSIGNED or config.get(ASSIGNED_FROM):
        body = {k: v for k, v in config.items()
                if k not in DEVICE_FIELDS and k not in (DIGEST_FIELD, ASSIGNED_FROM)}
        source = body.get("sourceIdentity")
        if isinstance(source, Mapping):
            body["sourceIdentity"] = {k: v for k, v in source.items() if k not in HARMONY_ONLY_SOURCE}
        return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"),
                                         ensure_ascii=False).encode()).hexdigest()
    return hashlib.sha256(json.dumps(dict(config), sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()).hexdigest()


def card_agnostic(config: Mapping) -> dict:
    """The same installation, made card-agnostic: device identity dropped, `cudaVisibleDevice`
    "assigned", and the digest recomputed over the rest."""
    out = {k: v for k, v in config.items() if k not in DEVICE_FIELDS and k != DIGEST_FIELD}
    out["cudaVisibleDevice"] = ASSIGNED
    out[DIGEST_FIELD] = installation_digest(out)
    return out


def bind_device(config: Mapping, visible: Optional[str], actual_uuid: str) -> str:
    """The physical card this worker runs on, verified; raises when it may not run here.

    `visible` is the CUDA_VISIBLE_DEVICES the worker was started with, `actual_uuid` the UUID
    the driver reports for device 0. A pinned installation must be on its card. An assigned one
    must have been given exactly one card, be on it, and carry a digest that matches its config
    (the digest no longer pins a card, so it has to pin everything else)."""
    actual = str(actual_uuid).removeprefix("GPU-")
    wanted = str(config.get("cudaVisibleDevice") or "")
    if wanted != ASSIGNED:
        if actual != wanted.removeprefix("GPU-"):
            raise RuntimeError("Actual physical CUDA device differs from installed configuration")
        return actual
    cards = [c.strip() for c in (visible or "").split(",") if c.strip()]
    if len(cards) != 1:
        raise RuntimeError("a card-agnostic installation needs exactly one assigned card "
                           f"(CUDA_VISIBLE_DEVICES={visible!r})")
    if actual != cards[0].removeprefix("GPU-"):
        raise RuntimeError("the driver's device 0 is not the card Harmony assigned")
    if config.get(DIGEST_FIELD) != installation_digest(config):
        raise RuntimeError("installation digest does not match its configuration")
    return actual


def main(argv=None) -> int:
    """python -m livestack_node.installation --card-agnostic CONFIG [--out PATH]: write the
    card-agnostic form of an installed config (to PATH, else stdout)."""
    import argparse
    from pathlib import Path
    ap = argparse.ArgumentParser(description="Make a managed worker's installation card-agnostic.")
    ap.add_argument("--card-agnostic", required=True, metavar="CONFIG")
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    text = json.dumps(card_agnostic(json.loads(Path(a.card_agnostic).read_text())), indent=2,
                      ensure_ascii=False) + "\n"
    if a.out:
        Path(a.out).write_text(text)
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
