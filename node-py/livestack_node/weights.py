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
import urllib.error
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


KEEP_MARKER = ".diskreap-keep"


def mark_kept(dirs, note: str) -> list:
    """Put a cleaner's keep marker (`.diskreap-keep`, which diskreap honours per Hugging Face
    repo and per directory tree) in each existing directory; returns the ones newly marked.

    The weights of units a host serves are not a re-downloadable cache: xc-tower-ubuntu's
    pinned LocateAnything-3B snapshot (a gated repo) was reaped as idle on 2026-12-02 and
    every perception warm failed until it was fetched again by hand."""
    marked = []
    for d in dirs:
        d = Path(d)
        f = d / KEEP_MARKER
        if d.is_dir() and not f.exists():
            try:
                f.write_text(note + "\n")
                marked.append(str(d))
            except OSError:
                pass
    return marked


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
          opener=None, cancelled=lambda: False, mirrors=(), sleep=time.sleep) -> dict:
    """Copy a snapshot's files from host broker ``source`` (or a nearer one in ``mirrors``
    that has the same blobs) into this host's cache. Each blob is verified against its
    content name before it is installed; existing verified blobs are kept; a cut transfer
    resumes from what arrived (HTTP Range). Returns {installed, kept, bytes}."""
    opener = opener or urllib.request.urlopen
    repo = repo_dir(model, hub)
    (repo / "blobs").mkdir(parents=True, exist_ok=True)
    snap = repo / "snapshots" / revision
    snap.mkdir(parents=True, exist_ok=True)
    installed = kept = done = 0
    sources = [*mirrors, source]
    for f in files:
        blob, rel, size = f["blob"], f["path"], int(f["size"])
        if not (_SHA256.fullmatch(blob) or _SHA1.fullmatch(blob)) or ".." in Path(rel).parts:
            raise ValueError(f"refusing a file that is not a content-named blob: {rel}")
        dest = repo / "blobs" / blob
        if not (dest.is_file() and dest.stat().st_size == size):
            tmp = dest.with_suffix(".incomplete")
            if tmp.exists() and tmp.stat().st_size > size:
                tmp.unlink()

            def url_for(src, rel=rel):
                return (f"{src.rstrip('/')}/harmony/weights/file?model={urllib.parse.quote(model)}"
                        f"&revision={revision}&path={urllib.parse.quote(rel)}")
            done += _pull(url_for, tmp, size, opener=opener, sources=sources, progress=progress,
                          done=done, cancelled=cancelled, sleep=sleep)
            h, git = _hasher(blob)
            if git:
                h.update(f"blob {size}\0".encode())
            with open(tmp, "rb") as fh:
                for chunk in iter(lambda: fh.read(CHUNK), b""):
                    h.update(chunk)
            if h.hexdigest() != blob:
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


# ---- weights that are not a Hugging Face snapshot (openspec 3.4) ---------------------------
#
# A unit whose files live at a path (a GGUF file, a CosyVoice checkpoint directory, a local
# models directory) declares it as the `weights_path` attribute. The source lists the files
# with their sha256 (kept beside the cache, keyed by size and mtime, so a 20 GB file is not
# hashed on every ask); the receiver streams each into the same path, verifies it, and keeps
# files that already match.

def _manifest_cache(root: str) -> Path:
    key = hashlib.sha256(root.encode()).hexdigest()[:16]
    d = os.environ.get("LIVESTACK_LEDGER_DIR") or os.path.expanduser("~/.cache/livestack")
    return Path(d) / "path-manifests" / f"{key}.json"


def path_manifest(root: str) -> Optional[dict]:
    """{kind: path, root, files: [{path, size, sha256}], bytes} for a file or directory."""
    import json
    top = Path(root)
    if not top.exists():
        return None
    paths = [top] if top.is_file() else sorted(p for p in top.rglob("*") if p.is_file())
    cache_file = _manifest_cache(root)
    try:
        cache = json.loads(cache_file.read_text())
    except (OSError, ValueError):
        cache = {}
    files = []
    for p in paths:
        rel = "" if p == top else str(p.relative_to(top))
        st = p.stat()
        hit = cache.get(rel)
        if not (hit and hit["size"] == st.st_size and hit["mtime_ns"] == st.st_mtime_ns):
            h = hashlib.sha256()
            with open(p, "rb") as fh:
                for chunk in iter(lambda: fh.read(CHUNK), b""):
                    h.update(chunk)
            hit = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": h.hexdigest()}
            cache[rel] = hit
        files.append({"path": rel, "size": hit["size"], "sha256": hit["sha256"]})
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(cache))
    except OSError:
        pass
    return {"kind": "path", "root": root, "files": files, "bytes": sum(f["size"] for f in files)}


def open_path_file(root: str, rel: str, allowed_roots) -> Path:
    """A file of a declared weights path, refusing anything else."""
    if root not in set(allowed_roots):
        raise FileNotFoundError("not the weights path of a unit served here")
    top = Path(root)
    path = top if not rel else top / rel
    if ".." in Path(rel).parts or not path.is_file():
        raise FileNotFoundError("no such file")
    if top.is_dir() and top.resolve() not in path.resolve().parents:
        raise FileNotFoundError("outside the weights path")
    return path


RETRIES = int(os.environ.get("LIVESTACK_WEIGHT_FETCH_RETRIES", "30"))
RETRY_S = float(os.environ.get("LIVESTACK_WEIGHT_FETCH_RETRY_S", "5"))


def _pull(url_for, tmp: Path, size: int, *, opener, sources, progress, done, cancelled, sleep) -> int:
    """Bring ``tmp`` to ``size`` bytes from the first source that answers, resuming from what
    it already holds (HTTP Range) and retrying through restarts of either end. Returns the
    bytes added. A source that refuses or keeps failing is passed over for the next."""
    added = 0
    tries = 0
    i = 0
    while True:
        have = tmp.stat().st_size if tmp.exists() else 0
        if have >= size:
            return added
        if cancelled():
            raise InterruptedError("fetch cancelled")
        src = sources[i % len(sources)]
        req = urllib.request.Request(url_for(src), headers={"Range": f"bytes={have}-"}) if have else url_for(src)
        try:
            with opener(req, timeout=60) as r:
                status = getattr(r, "status", 200)
                if have and status != 206:
                    have = 0                      # the source ignored the range: start over
                with open(tmp, "ab" if have else "wb") as out:
                    while True:
                        if cancelled():
                            raise InterruptedError("fetch cancelled")
                        chunk = r.read(CHUNK)
                        if not chunk:
                            break
                        out.write(chunk)
                        added += len(chunk)
                        if progress:
                            progress(done + added)
        except InterruptedError:
            raise
        except urllib.error.HTTPError as e:
            if e.code in (404, 403, 409, 416):
                i += 1                            # this source has no such file: the next one
                if i >= len(sources) * 2:
                    raise ValueError(f"no source has it ({e.code})")
                continue
            tries += 1
        except (OSError, ValueError):
            tries += 1                            # a cut connection or a restarting source
        else:
            if (tmp.stat().st_size if tmp.exists() else 0) < size:
                tries += 1
        if tries > RETRIES:
            got = tmp.stat().st_size if tmp.exists() else 0
            raise ValueError(f"transfer interrupted after {got} of {size} bytes, {tries} tries; "
                             f"the partial file is kept and the next fetch resumes it")
        if tries:
            i += 1 if len(sources) > 1 else 0
            sleep(RETRY_S)


def fetch_path(source: str, root: str, files: list, *, progress=None, opener=None,
               cancelled=lambda: False, unit_id: Optional[str] = None,
               mirrors=(), sleep=time.sleep) -> dict:
    """Copy a weights path to the same path here, every file verified against its sha256 (as
    ``source``, the unit's own host, lists it) before it is installed; matching files are
    kept. ``mirrors`` are nearer brokers asked first for each file: any copy with the same
    bytes will do, because the bytes are checked against the manifest, not trusted from the
    host that sent them. A cut transfer resumes from its verified prefix (HTTP Range)."""
    opener = opener or urllib.request.urlopen
    top = Path(root)
    installed = kept = done = 0
    sources = [*mirrors, source]
    for f in files:
        rel, size, digest = f["path"], int(f["size"]), f["sha256"]
        if ".." in Path(rel).parts or not _SHA256.fullmatch(digest):
            raise ValueError(f"refusing {rel!r}")
        dest = top if not rel else top / rel
        if dest.is_file() and dest.stat().st_size == size and _sha256_of(dest) == digest:
            kept += 1
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".incomplete")
        if tmp.exists() and tmp.stat().st_size > size:
            tmp.unlink()

        def url_for(src, rel=rel):
            return (f"{src.rstrip('/')}/harmony/weights/path-file?"
                    + (f"unit_id={unit_id}" if unit_id else f"root={urllib.parse.quote(root)}")
                    + f"&path={urllib.parse.quote(rel)}")
        done += _pull(url_for, tmp, size, opener=opener, sources=sources, progress=progress,
                      done=done, cancelled=cancelled, sleep=sleep)
        if _sha256_of(tmp) != digest:
            tmp.unlink(missing_ok=True)
            raise ValueError(f"{rel or root}: content does not match its sha256; not installed")
        os.replace(tmp, dest)
        installed += 1
    return {"installed": installed, "kept": kept, "bytes": done}


def _sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


# ---- the weight cache: what fetches put here, least recently served first out ------------

class FetchLedger:
    """Weights a fetch CREATED on this host (a Hugging Face repo or a weights path that was
    not here before), with when each was fetched and last seen served here. Only these are
    ever evicted, least recently served first, and never while a unit here serves them;
    weights installed by hand are not in the ledger and are never touched."""

    def __init__(self, path: Optional[Path] = None, clock=time.time):
        import json
        d = os.environ.get("LIVESTACK_LEDGER_DIR") or os.path.expanduser("~/.cache/livestack")
        self.path = Path(path or os.path.join(d, "weights-fetched.json"))
        self.clock = clock
        try:
            self.entries: Dict[str, dict] = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.entries = {}

    def _save(self) -> None:
        import json
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.entries, sort_keys=True))
        os.replace(tmp, self.path)

    def record(self, key: str, where: str, nbytes: int) -> None:
        now = self.clock()
        self.entries[key] = {"where": where, "bytes": int(nbytes), "fetched_at": now, "used_at": now}
        self._save()

    def touch(self, keys) -> None:
        now = self.clock()
        changed = False
        for k in keys:
            if k in self.entries:
                self.entries[k]["used_at"] = now
                changed = True
        if changed:
            self._save()

    def victims(self, need: int, protected) -> list:
        """Entries to evict, least recently served first, until ``need`` bytes are freed;
        [] when even all of them would not be enough."""
        out, freed = [], 0
        for key, e in sorted(self.entries.items(), key=lambda kv: kv[1]["used_at"]):
            if freed >= need:
                break
            if key in protected:
                continue
            out.append(key)
            freed += e["bytes"]
        return out if freed >= need else []

    def evict(self, key: str) -> int:
        e = self.entries.pop(key, None)
        if e is None:
            return 0
        where = Path(e["where"])
        if where.is_dir():
            shutil.rmtree(where, ignore_errors=True)
        elif where.exists():
            where.unlink()
        self._save()
        return e["bytes"]
