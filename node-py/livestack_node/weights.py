"""Fetching a unit's weights from a host that has them (fleet placement increment 5).

OFF by default: a host broker serves and fetches weights only with
LIVESTACK_WEIGHT_FETCH=on, and nothing fetches on its own; a fetch is asked for by hand
(`POST /harmony/units/<id>/fetch`). Weights are a Hugging Face snapshot (the unit's
`model` attribute, at its `revision` or the cached `refs/main`), copied into the receiving
host's Hugging Face cache in the same layout (blobs + snapshot symlinks), so an engine
pinned to that model and revision finds them offline.

Integrity without hashing the source: a Hugging Face blob is named by its content (the
sha256 of an LFS file, the git blob sha1 of a small one), so the receiver verifies every
file against its own name while it streams, and a mismatch is never installed.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Dict, Optional

_SHA256 = re.compile(r"[0-9a-f]{64}")
_SHA1 = re.compile(r"[0-9a-f]{40}")
CHUNK = 8 << 20


def hub_dir() -> Path:
    home = os.environ.get("HF_HOME") or os.path.expanduser("~/.cache/huggingface")
    return Path(os.environ.get("HF_HUB_CACHE") or Path(home) / "hub")


def repo_dir(model: str, hub: Optional[Path] = None) -> Path:
    return (hub or hub_dir()) / ("models--" + model.replace("/", "--"))


def snapshot(model: str, revision: Optional[str], hub: Optional[Path] = None) -> Optional[Path]:
    """The snapshot directory for model@revision (or the cached refs/main), or None."""
    repo = repo_dir(model, hub)
    rev = revision
    if not rev:
        try:
            rev = (repo / "refs" / "main").read_text().strip()
        except OSError:
            return None
    path = repo / "snapshots" / rev
    return path if path.is_dir() else None


def manifest(model: str, revision: Optional[str], hub: Optional[Path] = None) -> Optional[dict]:
    """{revision, files: [{path, blob, size}]} for a cached snapshot; None if absent.
    Only files whose blob is content-named are listed (every Hugging Face cache file)."""
    snap = snapshot(model, revision, hub)
    if snap is None:
        return None
    files = []
    for p in sorted(snap.rglob("*")):
        if p.is_dir():
            continue
        target = p.resolve()
        blob = target.name
        if not (_SHA256.fullmatch(blob) or _SHA1.fullmatch(blob)) or not target.is_file():
            continue
        files.append({"path": str(p.relative_to(snap)), "blob": blob, "size": target.stat().st_size})
    return {"model": model, "revision": snap.name, "files": files,
            "bytes": sum(f["size"] for f in files)}


def open_file(model: str, revision: str, rel: str, hub: Optional[Path] = None) -> Path:
    """The file ``rel`` of a cached snapshot, refusing anything outside it."""
    snap = snapshot(model, revision, hub)
    if snap is None:
        raise FileNotFoundError("no such snapshot")
    path = (snap / rel)
    if ".." in Path(rel).parts or not path.resolve().is_file():
        raise FileNotFoundError("no such file")
    blobs = (repo_dir(model, hub) / "blobs").resolve()
    if path.resolve().parent != blobs:
        raise FileNotFoundError("not a cache blob")
    return path.resolve()


def _hasher(blob: str):
    if _SHA256.fullmatch(blob):
        return hashlib.sha256(), None
    return hashlib.sha1(), True              # git blob: "blob <len>\\0" prefix


def fetch(source: str, model: str, revision: str, files: list, *, hub: Optional[Path] = None,
          progress: Optional[Callable[[int], None]] = None,
          opener=None, cancelled=lambda: False) -> dict:
    """Copy a snapshot's files from host broker ``source`` into this host's cache. Each blob
    is verified against its content name before it is installed; existing verified blobs are
    kept. Returns {installed, kept, bytes}."""
    opener = opener or urllib.request.urlopen
    repo = repo_dir(model, hub)
    (repo / "blobs").mkdir(parents=True, exist_ok=True)
    snap = repo / "snapshots" / revision
    snap.mkdir(parents=True, exist_ok=True)
    installed = kept = done = 0
    for f in files:
        blob, rel, size = f["blob"], f["path"], int(f["size"])
        if not (_SHA256.fullmatch(blob) or _SHA1.fullmatch(blob)) or ".." in Path(rel).parts:
            raise ValueError(f"refusing a file that is not a content-named blob: {rel}")
        dest = repo / "blobs" / blob
        if not (dest.is_file() and dest.stat().st_size == size):
            tmp = dest.with_suffix(".incomplete")
            h, git = _hasher(blob)
            if git:
                h.update(f"blob {size}\0".encode())
            url = (f"{source.rstrip('/')}/harmony/weights/file?model={urllib.parse.quote(model)}"
                   f"&revision={revision}&path={urllib.parse.quote(rel)}")
            with opener(url, timeout=60) as r, open(tmp, "wb") as out:
                while True:
                    if cancelled():
                        raise InterruptedError("fetch cancelled")
                    chunk = r.read(CHUNK)
                    if not chunk:
                        break
                    h.update(chunk)
                    out.write(chunk)
                    done += len(chunk)
                    if progress:
                        progress(done)
            if h.hexdigest() != blob or tmp.stat().st_size != size:
                tmp.unlink(missing_ok=True)
                raise ValueError(f"{rel}: content does not match its blob name; not installed")
            os.replace(tmp, dest)
            installed += 1
        else:
            kept += 1
        link = snap / rel
        link.parent.mkdir(parents=True, exist_ok=True)
        target = os.path.relpath(dest, link.parent)
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(target)
    refs = repo / "refs" / "main"
    if not refs.exists():
        refs.parent.mkdir(parents=True, exist_ok=True)
        refs.write_text(revision)
    return {"installed": installed, "kept": kept, "bytes": done}


def disk_room(hub: Optional[Path] = None) -> int:
    path = hub or hub_dir()
    path.mkdir(parents=True, exist_ok=True)
    return shutil.disk_usage(path).free


class FetchJobs:
    """One background fetch per unit; status kept in memory (a restart forgets a job, and a
    fetch asked again keeps the blobs already verified)."""

    def __init__(self):
        self.jobs: Dict[str, dict] = {}
        self._lock = threading.Lock()

    def start(self, unit_id: str, run: Callable[[Callable[[int], None]], dict], total: int) -> dict:
        with self._lock:
            job = self.jobs.get(unit_id)
            if job and job["state"] == "running":
                return job
            job = {"unit_id": unit_id, "state": "running", "bytes": 0, "total": total,
                   "started_at": time.time()}
            self.jobs[unit_id] = job

        def body():
            try:
                job.update(run(lambda n: job.__setitem__("bytes", n)), state="done")
            except Exception as e:
                job.update(state="failed", error=f"{type(e).__name__}: {e}"[:300])
            job["ended_at"] = time.time()
        threading.Thread(target=body, daemon=True, name=f"fetch-{unit_id}").start()
        return job
