"""CPU-only YakGrid facade with a disposable, privately listening GPU worker.

The public HTTP/WebSocket listener survives model eviction. A worker starts only
from YakGrid's warm operation; public inference first asks the broker to grant
that warm. Evicting the last model terminates and reaps the worker's entire
delegated cgroup, including engines which create their own process sessions.
No accelerator library is imported by this process.
"""
from __future__ import annotations

import asyncio, contextvars
import collections
from contextlib import asynccontextmanager
import copy
import hashlib
import inspect
import json
import logging
import os
from pathlib import Path
import re
import signal
import subprocess
import statistics
import sys
import threading
import time
import uuid
from urllib.parse import parse_qsl, urlencode
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Iterable, Optional

import httpx
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse


HOP_HEADERS = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
               'te', 'trailer', 'transfer-encoding', 'upgrade', 'host', 'content-length'}


async def voice_upload_engine(body, content_type):
    """Warm the uploaded voice's engine. Keep the original multipart body for the worker."""
    from starlette.datastructures import Headers
    from starlette.formparsers import MultiPartException, MultiPartParser

    async def chunks():
        for start in range(0, len(body), 65536):
            yield bytes(body[start:start + 65536])

    try:
        form = await MultiPartParser(Headers({'content-type': content_type}), chunks()).parse()
    except (MultiPartException, ValueError):
        raise HTTPException(400, 'invalid voice upload') from None
    try:
        return form.get('engine')
    finally:
        await form.close()


class UnknownUnitError(Exception):
    def __init__(self, unit):
        super().__init__(f'unknown unit: {unit!r}')
        self.unit = unit

log = logging.getLogger('livestack.process_node')


def host_health_hold(path):
    """This host's durable health gate as a refusal reason, or None when eligible.

    Same file and the same fail-closed rules as livestack_node/host_health.py (kept stdlib and
    self-contained here because the facade is installed standalone): absent or `"state":
    "eligible"` admits; `"held"`, unreadable or malformed refuses. Read per call, so writing the
    file takes the node out of routing (`ready` false) with no restart, and nothing a capacity
    change or reboot does can clear it."""
    try:
        with open(path, 'rb') as handle:
            raw = handle.read(4097)
    except FileNotFoundError:
        return None
    except OSError as error:
        return f'host health file unreadable: {type(error).__name__}'
    if len(raw) > 4096:
        return 'host health file exceeds 4 KiB'
    try:
        doc = json.loads(raw)
    except ValueError:
        return 'host health file is not JSON'
    if not isinstance(doc, dict) or doc.get('state') not in ('held', 'eligible', 'eligible-with-caveats'):
        return "host health file has no state 'held', 'eligible' or 'eligible-with-caveats'"
    if doc['state'] in ('eligible', 'eligible-with-caveats'):
        return None
    reason = doc.get('reason') if isinstance(doc.get('reason'), str) else ''
    return ('host health held: ' + (reason or 'held (no reason given)'))[:240]


UNITS_PROBE_TIMEOUT_S = 30


def machine_name():
    """The machine a card belongs to: `LIVESTACK_MACHINE_ID`, else the hostname. Never a
    node's chosen `host_id` (096328b4): xc-tower-ubuntu's user-unit facades call themselves
    `xc-tower-ubuntu-polytts-...`, and their cards would be ids no other node or broker
    uses."""
    import socket
    return (os.environ.get('LIVESTACK_MACHINE_ID') or '').strip() or socket.gethostname()


def lift_env_revisions(rows, env):
    """A unit naming a Hugging Face `model` and no `revision` takes the revision its worker is
    pinned to in the environment, so the catalog (and the self-healing fetch, which fetches by
    model@revision) knows it: xc-tower-ubuntu's LocateAnything-3B was pinned only as
    LOCATEANYTHING_REVISION in its unit, and when its snapshot was reaped nothing in YakGrid
    knew which revision to fetch back (2026-12-04).

    A variable matches when its name ends in REVISION, its value is a 40-hex commit, and the
    word before (LOCATEANYTHING in LOCATEANYTHING_REVISION, DRAMA3 in POLYTTS_DRAMA3_MODEL_REVISION)
    is part of the model's name. Exactly one match is lifted; none or several change nothing."""
    import re as _re
    norm = lambda t: _re.sub(r'[^a-z0-9]', '', t.lower())
    for row in rows:
        attrs = row.get('attributes') or {}
        model = attrs.get('model')
        if not isinstance(model, str) or '/' not in model or attrs.get('revision'):
            continue
        name = norm(model.split('/', 1)[1])
        found = set()
        for key, value in env.items():
            if not key.upper().endswith('REVISION') or not _re.fullmatch(r'[0-9a-f]{40}', str(value)):
                continue
            words = [w for w in _re.split(r'_+', key.upper()) if w not in ('REVISION', 'MODEL', '')]
            if words and norm(words[-1]) and norm(words[-1]) in name:
                found.add(str(value))
        if len(found) == 1:
            row['attributes'] = {**attrs, 'revision': found.pop()}


# --- shared with gpu_identity.py: keep both copies identical ---
NO_GPU = 'no-gpu'       # the device id suffix of a GPU node on a host that has no card for it
_GPU_UUID = re.compile(r'GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}')
_stuck_smi = []         # an nvidia-smi that outlived its timeout (a hung driver ignores SIGKILL)


def card_suffix(gpu_uuid):
    return hashlib.sha256(gpu_uuid[4:].encode()).hexdigest()[:8]


def pci_nvidia_cards():
    """NVIDIA display controllers on the PCI bus, or None where that cannot be read."""
    root, count = '/sys/bus/pci/devices', 0
    if os.path.exists('/dev/dxg'):      # WSL: the card is not on the guest's bus
        return None
    try:
        for slot in os.listdir(root):
            with open(f'{root}/{slot}/vendor') as fh:
                vendor = fh.read().strip()
            with open(f'{root}/{slot}/class') as fh:
                count += vendor == '0x10de' and fh.read().startswith('0x03')
    except OSError:
        return None
    return count


def read_cards(timeout=10):
    """`(state, {id suffix: uuid}, detail)`; state is "ok", "none" or "unreadable".

    The PCI bus is asked first. With no card on it nvidia-smi is not run at all: each call makes
    the kernel load the driver again and log "No NVIDIA GPU found" (zz-leaky, 2026-12-30)."""
    on_bus = pci_nvidia_cards()
    if on_bus == 0:
        return 'none', {}, 'no NVIDIA card on the PCI bus'
    if _stuck_smi and _stuck_smi[0].poll() is None:
        return 'unreadable', {}, 'an earlier nvidia-smi is still hung'
    del _stuck_smi[:]
    lines, clean = [], False
    try:
        proc = subprocess.Popen(['nvidia-smi', '--query-gpu=uuid', '--format=csv,noheader'],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            out = proc.communicate(timeout=timeout)[0]
            lines = [line.strip() for line in out.splitlines() if line.strip()]
            clean = proc.returncode == 0
            detail = f"nvidia-smi exit {proc.returncode}: {' | '.join(lines)[:200]}"
        except subprocess.TimeoutExpired:
            proc.kill()                 # and no wait(): a hung driver would hang this process too
            _stuck_smi.append(proc)
            detail = f'nvidia-smi did not answer in {timeout} s'
    except FileNotFoundError:
        detail = 'nvidia-smi is not installed'
        if sys.platform == 'darwin':
            return 'none', {}, detail
    except OSError as error:
        detail = f'nvidia-smi did not run: {type(error).__name__}'
    cards = {card_suffix(line): line for line in lines if _GPU_UUID.fullmatch(line)}
    if cards and clean and len(cards) == len(lines) and (on_bus is None or on_bus <= len(cards)):
        return 'ok', cards, detail
    return 'unreadable', cards, f'{detail}; NVIDIA cards on the PCI bus: {on_bus}'


def settle_card(device_id, gpu_uuid, machines):
    """The card a configuration really means: `(device_id, gpu_uuid, problem, note)`.

    A configured card that is present is returned unchanged, and so is an id that names no
    NVIDIA card of this host (`mac/mlx0`, `host/cpu`, another machine's), without reading the
    driver. `machines`: this machine's names, its own first. Otherwise `note` says what was configured and what was found, and the answer is the
    present card if the id or the uuid still names one, or the host's only card under its own
    id. `problem` (no GPU work may start) is set when there is no such card, and when the driver
    cannot be read: then the configured id is kept, because nothing says it is gone."""
    prefix, _, suffix = (device_id or '').rpartition('/')
    if gpu_uuid and not _GPU_UUID.fullmatch(gpu_uuid):
        return device_id, gpu_uuid, None, None
    by_id = bool(re.fullmatch('[0-9a-f]{8}', suffix)) and (bool(gpu_uuid) or prefix in machines)
    if not by_id and not gpu_uuid:
        return device_id, gpu_uuid, None, None
    state, cards, detail = read_cards()
    id_here, uuid_here = by_id and suffix in cards, gpu_uuid in cards.values()
    if (id_here or not by_id) and (uuid_here or not gpu_uuid):
        return device_id, gpu_uuid, None, None
    prefix = prefix or next(iter(machines))
    found = ', '.join(f'{prefix}/{s} ({u})' for s, u in sorted(cards.items())) or 'no card'
    named = f"configured card {device_id or ''} ({gpu_uuid or 'no uuid'})"
    if id_here or uuid_here or (state == 'ok' and len(cards) == 1):
        use = suffix if id_here else card_suffix(gpu_uuid) if uuid_here else next(iter(cards))
        return (f'{prefix}/{use}', cards[use], None,
                f'{named} does not match this host; found {found}; using {prefix}/{use}')
    if state == 'unreadable':
        problem = f'NVIDIA driver cannot be read ({detail})'
        return device_id, gpu_uuid, problem, f'{named}: {problem}; no GPU work until it reads'
    problem = f'{named} is not in this host; found {found}'
    return f'{prefix}/{NO_GPU}', None, problem, f'{problem}; no GPU device advertised'
# --- end shared ---


def gpu_inventory(machine):
    """Every NVIDIA card on this host: `[{"id", "uuid", "capacity", "free"}]`, read with
    nvidia-smi (no CUDA context in the facade). The id is YakGrid's device id for that card,
    `<machine>/<sha256(uuid)[:8]>` with the uuid as torch reports it (no `GPU-` prefix), so it
    is the same id a worker pinned to the card reports for itself (facade.resolve_device_id)."""
    out = subprocess.run(['nvidia-smi', '--query-gpu=uuid,memory.total,memory.free',
                          '--format=csv,noheader,nounits'],
                         capture_output=True, text=True, timeout=10, check=True).stdout
    cards = []
    for row in out.strip().splitlines():
        uuid_, total, free = (v.strip() for v in row.split(','))
        bare = uuid_[4:] if uuid_.startswith('GPU-') else uuid_
        cards.append({'id': f"{machine}/{hashlib.sha256(bare.encode()).hexdigest()[:8]}",
                      'uuid': uuid_, 'capacity': {'vram_bytes': int(total) * 1048576},
                      'free': {'vram_bytes': int(free) * 1048576}})
    return cards


def gpu_process_memory():
    """`[(pid, used_bytes, gpu_uuid)]` for every compute process on this host's NVIDIA
    cards, from the driver's per-process accounting (nvidia-smi; no CUDA in the facade)."""
    out = subprocess.run(['nvidia-smi', '--query-compute-apps=pid,used_memory,gpu_uuid',
                          '--format=csv,noheader,nounits'],
                         capture_output=True, text=True, timeout=10, check=True).stdout
    rows = []
    for line in out.strip().splitlines():
        try:
            pid, used, uuid_ = (v.strip() for v in line.split(','))
            rows.append((int(pid), int(used) * 1048576, uuid_))
        except ValueError:
            continue
    return rows


def process_tree(pid):
    """``pid`` and every descendant, from /proc."""
    seen, todo = set(), [int(pid)]
    while todo:
        p = todo.pop()
        if p in seen:
            continue
        seen.add(p)
        try:
            for task in os.listdir(f'/proc/{p}/task'):
                try:
                    with open(f'/proc/{p}/task/{task}/children') as fh:
                        todo.extend(int(c) for c in fh.read().split())
                except OSError:
                    pass
        except OSError:
            continue
    return seen


# A measured hold this far above the footprint is news (raise it); below, noise.
MEASURE_TOLERANCE_BYTES = 512 * 1048576


UNITS_PROBE_ATTEMPTS = 3
UNITS_PROBE_RETRY_S = 2.0
# An interpreter that dies in start-up with EINTR is retried longer, doubling the wait (2, 4, 8,
# 16, 30 s): on xc-mac-studio a launchd job's first reads of an external volume (TCC's check of
# a new process) failed with EINTR for over 4 s, through three 2 s retries, and a bootstrapped
# test agent reproduced it on its first spawn only (2026-12-03).
UNITS_PROBE_EINTR_ATTEMPTS = 6
UNITS_PROBE_RETRY_MAX_S = 30.0


def probe_units(config):
    """`config` with its declared `units` cut to the ones the worker says can load here.

    The worker is not running when the node announces (it starts lazily on a warm), so a declared
    row can name a unit whose model files are absent, and a broker then evicts real work to warm a
    load certain to fail. Optional `units_probe` is an argv, run once here with the worker's env and
    cwd, that prints a JSON list of unit kinds that can load (polytts: `python engines.py`). Rows
    it does not name are dropped and logged; footprints stay from the config. A probe that fails,
    times out or prints something else changes nothing: the declared rows stand (logged), because
    an unreadable probe is not evidence that a unit is absent. If `default_unit` is dropped, the
    first surviving declared row becomes the default. If no row survives, the node refuses to
    start: it has nothing it could serve."""
    probe = config.get('units_probe')
    if not probe:
        return config
    env = {**os.environ, **config.get('env', {})}
    try:
        # A probe that fails is tried again a few times before the declared rows stand: on
        # xc-mac-studio (2026-12-03) the probe's interpreter died at start-up with EINTR
        # while launchd was bootstrapping the job, and the node announced its units without
        # the attributes the probe declares, which took them out of the fleet catalog.
        attempt, attempts = 0, UNITS_PROBE_ATTEMPTS
        while True:
            done = subprocess.run(probe, env=env, cwd=config.get('cwd'), stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, timeout=UNITS_PROBE_TIMEOUT_S)
            if not done.returncode:
                break
            if 'Interrupted system call' in (done.stderr or ''):
                attempts = UNITS_PROBE_EINTR_ATTEMPTS
            attempt += 1
            if attempt >= attempts:
                break
            wait = min(UNITS_PROBE_RETRY_S * 2 ** (attempt - 1), UNITS_PROBE_RETRY_MAX_S)
            log.warning('units_probe exit %d (try %d); trying again in %.0fs: %s', done.returncode,
                        attempt, wait, (done.stderr or '').strip()[-120:])
            time.sleep(wait)
        if done.returncode:
            raise RuntimeError(f'exit {done.returncode}: {done.stderr.strip()[-300:]}')
        present = json.loads(done.stdout)
        if not isinstance(present, list) or not all(
                isinstance(kind, str) or (isinstance(kind, dict) and isinstance(kind.get('kind'), str))
                for kind in present):
            raise ValueError('not a JSON list of unit kinds')
        # A probe may print rows, {kind, attributes}: what the provider declares its units
        # ARE (polytts `engines.py --declare`, polyasr `yakgrid_units.py`). Their attributes
        # are merged into the declared rows, the config's own keys winning, so the fleet sees
        # them without a hand-copied attributes block on every host.
        rows_declared = [k for k in present if isinstance(k, dict)]
        declared = {k['kind']: dict(k.get('attributes') or {}) for k in rows_declared}
        present = [k['kind'] if isinstance(k, dict) else k for k in present]
    except Exception as error:
        log.warning('units_probe failed (%s: %s); keeping the declared units',
                    type(error).__name__, str(error)[:300])
        return config
    kept = [({**row, 'attributes': {**declared[row['kind']], **(row.get('attributes') or {})}}
             if declared.get(row['kind']) else row)
            for row in config['units'] if row['kind'] in present]
    # A unit the provider declares in full (kind, attributes, footprint) that the config
    # does not list is offered too: the provider, not a per-host file, says what it serves
    # (zz-leaky 2026-12-03: qwen's weights were fetched, its config listed only voxcpm).
    listed = {row['kind'] for row in config['units']}
    for k in rows_declared:
        if k['kind'] not in listed and isinstance(k.get('footprint'), dict) and k.get('attributes'):
            kept.append({'kind': k['kind'], 'footprint': dict(k['footprint']),
                         'attributes': dict(k['attributes']), 'footprint_source': 'declared'})
            listed.add(k['kind'])
            log.warning('unit %s offered: the provider declares it and the config does not list it',
                        k['kind'])
    for row in config['units']:
        if row['kind'] not in present:
            log.warning('unit %s not offered: units_probe says it cannot load on this host (%s)',
                        row['kind'], done.stderr.strip()[-300:] or 'no reason given')
    if not kept:
        raise RuntimeError('process_node_units_probe_left_no_unit')
    result = {**config, 'units': kept}
    if config.get('default_unit') not in present:
        result['default_unit'] = kept[0]['kind']
        log.warning('default_unit %s dropped; default is now %s',
                    config.get('default_unit'), result['default_unit'])
    return result



def with_host_ram(row: dict, peak: int) -> dict:
    """Give a unit row that declares no host RAM the worker's measured RESIDENT peak as
    `footprint.ram_bytes` (a declared `ram_bytes` always wins), labelled
    `measured-resident`: it counts no swap, so the broker may gate a commit on it."""
    fp = row.get('footprint')
    if not peak:
        return row
    if isinstance(fp, dict) and 'ram_bytes' not in fp:
        row['footprint'] = {**fp, 'ram_bytes': int(peak)}
        row['host_ram_source'] = 'measured-resident'
    elif isinstance(fp, (int, float)) and not isinstance(fp, bool):
        row['footprint'] = {'vram_bytes': int(fp), 'ram_bytes': int(peak)}
        row['host_ram_source'] = 'measured-resident'
    return row


def system_host_memory(path='/proc/meminfo'):
    """This host's RAM as a broker's host pool reads it (`meters.host_mem` shape):
    {"total_bytes", "available_bytes"}, or None where /proc/meminfo is unreadable.

    `with_host_ram` gives a unit a measured `ram_bytes`, and a broker refuses a unit
    with a host dimension on a host nobody measures (`host memory unmeasured`). A
    broker older than its own host-RAM fallback (livestack 2026-12-02) then refused
    every cold load once the first one had been measured: zz-joe's PolyASR,
    2026-12-09. The node that adds the dimension reports the measurement too."""
    try:
        mem = _status_kib(path, ('MemTotal', 'MemAvailable'))
    except (OSError, ValueError):
        return None
    if not mem['MemTotal']:
        return None
    return {'total_bytes': mem['MemTotal'], 'available_bytes': mem['MemAvailable']}


def _status_kib(path, keys):
    out = dict.fromkeys(keys, 0)
    with open(path) as fh:
        for line in fh:
            k = line.split(':', 1)[0]
            if k in out:
                out[k] = int(line.split()[1]) * 1024
    return out


def worker_host_memory(pid: int, cgroup=None) -> dict:
    """What a worker holds in host memory now: `resident` (anonymous + shared memory
    it cannot drop; page cache it read its weights through is not counted, the kernel
    reclaims that), `swap` (swapped out) and `pinned` (locked, unswappable: a CUDA
    pinned arena). From the worker's cgroup when it has one (memory.stat, memory.swap
    .current), else summed over its process tree from /proc. Zeros when unreadable.

    Was resident + swap (VmRSS + VmSwap): FLUX depth's figure became 59 GB on a 62 GB
    host after it had been paged out, MemAvailable could never meet it, and a commit
    gated on it refused FLUX every time (2026-12-02)."""
    out = {'resident': 0, 'swap': 0, 'pinned': 0}
    pids = process_tree(pid) if pid else set()
    for p in pids:
        try:
            st = _status_kib(f'/proc/{p}/status', ('RssAnon', 'RssShmem', 'VmSwap', 'VmPin', 'VmLck'))
        except (OSError, ValueError):
            continue
        out['resident'] += st['RssAnon'] + st['RssShmem']
        out['swap'] += st['VmSwap']
        out['pinned'] += max(st['VmPin'], st['VmLck'])
    if cgroup is not None:
        try:
            stat = {}
            for line in (Path(cgroup) / 'memory.stat').read_text().splitlines():
                k, _, v = line.partition(' ')
                stat[k] = int(v)
            out['resident'] = stat.get('anon', 0) + stat.get('shmem', 0)
            swap = Path(cgroup) / 'memory.swap.current'
            if swap.exists():
                out['swap'] = int(swap.read_text())
        except (OSError, ValueError):
            pass
    return out


def worker_host_bytes(pid: int) -> int:
    """Resident host memory of a worker's process tree (no swap, no page cache)."""
    return worker_host_memory(pid)['resident']



# The id `begin` gives one request's asks to the broker (`admit` sends it), so every
# refusal can name it. A context variable, not a parameter: `admit` is overridden as
# `admit(unit)` by callers and tests.
_ADMIT_ID = contextvars.ContextVar('yakgrid_admit_id', default=None)

# How long a facade waits between asking again after a grant that did not warm.
GRANT_RETRY_POLL_S = float(os.environ.get('LIVESTACK_GRANT_RETRY_POLL_S', '5'))

# ---- measured footprints: the store (openspec yakgrid-fleet-units-measured-footprints-drain 1.1).
# Kept in this file because a facade release is this one file.
#
# Measured footprints: what each unit held, per load, kept as samples (openspec
# yakgrid-fleet-units-measured-footprints-drain, task 1.1).
#
# One append-only JSONL file per node. A sample is one load's peak (or a worker's stated
# need on a refused grant), keyed by unit and SHAPE, the number of cards it was placed on:
# a split pays a margin per card, so one figure for every layout is wrong for all but one.
# A unit's figure for a shape is the largest of its last ``window`` samples, with the
# per-card split, host RAM and pinned bytes of the samples too. It grows at once on a
# larger sample and comes down only after ``window`` smaller ones, so a leak or a one-off
# spike does not pin a unit forever, and one quiet load does not undo a real need.
#
# The file is bounded: past ``max_lines`` it is rewritten with the last ``window`` samples
# of each (unit, shape). Corrupt lines are skipped.
FOOTPRINT_WINDOW = int(os.environ.get("LIVESTACK_FOOTPRINT_WINDOW", "5"))
FOOTPRINT_MAX_LINES = 2000


class FootprintStore:
    def __init__(self, path, window: int = FOOTPRINT_WINDOW, max_lines: int = FOOTPRINT_MAX_LINES,
                 cards: Iterable[str] = (), replaced: Optional[str] = None):
        """``cards``: the devices this node has now; a sample taken only on others is not used.
        ``replaced``: the device its configuration still names but the host no longer has. Samples
        from before samples named their card were that card's, so the file is set aside once
        (`<name>.<card>.jsonl`) and learning starts over."""
        cards, unnamed = set(cards), 0
        self.path = Path(path)
        self.window = max(1, int(window))
        self.max_lines = max_lines
        self._lock = threading.Lock()
        self._samples: Dict[tuple, deque] = defaultdict(lambda: deque(maxlen=self.window))
        self._lines = 0
        try:
            with open(self.path) as fh:
                for line in fh:
                    self._lines += 1
                    try:
                        s = json.loads(line)
                        on = s.get("devices")
                        if replaced and not on:
                            unnamed += 1
                            continue
                        if cards and on and cards.isdisjoint(on):
                            continue
                        self._samples[(str(s["unit"]), int(s["shape"]))].append(s)
                    except (ValueError, KeyError, TypeError):
                        continue
            if unnamed:
                os.replace(self.path, self.path.with_suffix(f".{replaced.rpartition('/')[2]}.jsonl"))
                self._compact()
        except OSError:
            pass

    def append(self, unit: str, shape: int, *, vram_bytes: int = 0, per_card: Optional[Iterable[int]] = None,
               ram_bytes: int = 0, pinned_bytes: int = 0, source: str = "measured-load",
               declared: Optional[int] = None, devices: Iterable[str] = ()) -> bool:
        """Record one sample; returns whether the unit's figure for this shape changed.
        ``declared`` is the footprint the unit was declared with when the sample was taken:
        a new declaration starts the unit's learning over (see `figure`)."""
        s = {"at": time.time(), "unit": unit, "shape": int(shape), "vram_bytes": int(vram_bytes),
             "per_card": [int(b) for b in (per_card or [])], "ram_bytes": int(ram_bytes),
             "pinned_bytes": int(pinned_bytes), "source": source, "declared": declared,
             **({"devices": list(devices)} if devices else {})}
        with self._lock:
            before = self.figure(unit, shape, declared)
            self._samples[(unit, int(shape))].append(s)
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.path, "a") as fh:
                    fh.write(json.dumps(s) + "\n")
                self._lines += 1
                if self._lines > self.max_lines:
                    self._compact()
            except OSError:
                pass
            after = self.figure(unit, shape, declared)
            key = lambda f: f and (f["vram_bytes"], f["ram_bytes"], f["pinned_bytes"])
            return key(after) != key(before)

    def _compact(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        rows = [s for q in self._samples.values() for s in q]
        with open(tmp, "w") as fh:
            for s in sorted(rows, key=lambda r: r["at"]):
                fh.write(json.dumps(s) + "\n")
        os.replace(tmp, self.path)
        self._lines = len(rows)

    def figure(self, unit: str, shape: int, declared: Optional[int] = None) -> Optional[dict]:
        """The unit's footprint for ``shape`` cards: the largest of its last samples (those
        taken under the current declaration when ``declared`` is given). Shape 0 is a need
        stated without a layout."""
        q = [s for s in self._samples.get((unit, int(shape))) or ()
             if declared is None or s.get("declared") in (None, declared)]
        if not q:
            return None
        top = max(q, key=lambda s: s["vram_bytes"])
        out = {"vram_bytes": top["vram_bytes"], "per_card": list(top.get("per_card") or []),
               "source": top.get("source", "measured-load"), "samples": len(q)}
        for k in ("ram_bytes", "pinned_bytes"):
            out[k] = max(int(s.get(k) or 0) for s in q)
        return out

    def shapes(self, unit: str, declared: Optional[int] = None) -> Dict[int, dict]:
        out = {}
        for (u, shape) in list(self._samples):
            if u == unit:
                f = self.figure(u, shape, declared)
                if f:
                    out[shape] = f
        return out


def needs_path(config):
    """The per-node learned-needs file before the footprint store (2026-12-02). Read once,
    to move its figures into the store, then renamed `*.migrated`."""
    name = str(config.get('node_id') or config.get('kind')).replace('/', '-').replace(':', '-')
    return Path.home() / '.cache' / 'livestack' / f'needs-{name}.json'


_SECRET_ENV = ('TOKEN', 'SECRET', 'PASSWORD', 'KEY', 'CREDENTIAL')


def launch_recipe(config):
    """How this node runs, for the unit catalog: its whole config except who and where it is
    (host_id, node_id, port are the new node's own) and env values whose names look like
    credentials. A host's config can be generated from it (`catalog_node.py --host-files`)
    and must come out identical to the file the node read."""
    out = {k: copy.deepcopy(v) for k, v in config.items() if k not in ('host_id', 'node_id', 'port')}
    out['env'] = {k: v for k, v in (config.get('env') or {}).items()
                  if not any(word in k.upper() for word in _SECRET_ENV)}
    out['port_hint'] = config.get('port')
    out['host_id_hint'] = config.get('host_id')    # a node may name itself (xc-tower-ubuntu-glm-ocr)
    out['node_id_hint'] = config.get('node_id')
    return out


class RequestLog:
    """One JSON line per request this node was asked to serve: what the learned-demand policy
    reads (openspec `yakgrid-learns-who-is-waiting`). Same record style and rules as
    `demand_log.DemandLog`, self-contained because the facade is installed as one file.

    Bound and enforcer, this writer: `max_bytes` per file, `FILES` files, and nothing older than
    `max_age_s` (checked on every append). No age window disables it; that never means "keep
    for ever". Writes run on one thread, off the request path; a failed write is counted and
    shown in `/health`, never raised."""

    FILES = 4

    def __init__(self, path, max_age_s, max_bytes=4 * 1024 * 1024, clock=time.time):
        self.path, self.max_age_s, self.max_bytes = Path(path), max_age_s, max_bytes
        self.clock, self.oldest = clock, None
        self.written = self.failed = 0
        self.writer = ThreadPoolExecutor(1, 'request-log') if max_age_s else None

    def record(self, **fields):
        if self.writer is not None:
            self.writer.submit(self._append, fields)

    def _append(self, fields):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._bound()
            with open(self.path, 'a', encoding='utf-8') as handle:
                handle.write(json.dumps(fields, separators=(',', ':')) + '\n')
            if self.oldest is None:
                self.oldest = fields.get('ts') or self.clock()
            self.written += 1
        except Exception as exc:
            self.failed += 1
            log.warning('request log: %s not written: %s', self.path, exc)

    def _bound(self):
        cutoff = self.clock() - self.max_age_s
        if self.path.exists():
            if self.oldest is None:
                with open(self.path, encoding='utf-8') as handle:
                    try: self.oldest = float(json.loads(handle.readline())['ts'])
                    except (ValueError, KeyError, TypeError): self.oldest = self.path.stat().st_mtime
            if self.path.stat().st_size >= self.max_bytes or self.oldest < cutoff:
                for n in range(self.FILES - 1, 0, -1):
                    older = Path(f'{self.path}.{n - 1}') if n > 1 else self.path
                    if older.exists(): os.replace(older, f'{self.path}.{n}')
                self.oldest = None
        for n in range(1, self.FILES):
            rotated = Path(f'{self.path}.{n}')
            if rotated.exists() and rotated.stat().st_mtime < cutoff: rotated.unlink()

    def status(self):
        return {'enabled': self.writer is not None, 'written': self.written, 'failed': self.failed}


def request_log(config, suffix=''):
    """This node's request log, beside yakgrid-llm's (`suffix` names a sibling log). `demand_log_age_days` in its config, else
    `YAKGRID_DEMAND_LOG_AGE_DAYS`; neither set disables it."""
    days = config.get('demand_log_age_days') or os.environ.get('YAKGRID_DEMAND_LOG_AGE_DAYS')
    root = (config.get('demand_log_dir') or os.environ.get('YAKGRID_DEMAND_LOG_DIR')
            or Path.home() / '.cache/livestack/demand')
    name = 'node-' + str(config.get('node_id') or config.get('port') or 'unnamed').replace(':', '-').replace('/', '-')
    return RequestLog(Path(root) / f'{name}{suffix}.jsonl', float(days) * 86400 if days else None)


COLD_SAMPLES = 20
RESIDENCY_NOTE_S = 300      # how often the residency log samples a node where nothing happens


def cold_waits_from(demand):
    """Recent cold-start waits per unit from this node's request log, so a restart does not
    forget them. An unreadable line or file is no sample, never a zero."""
    waits = {}
    if demand.writer is None or not demand.path.exists():
        return waits
    try:
        lines = demand.path.read_text(encoding='utf-8').splitlines()
    except OSError as exc:
        log.warning('request log: %s not read: %s', demand.path, exc)
        return waits
    for line in lines:
        try: row = json.loads(line)
        except ValueError: continue
        if row.get('cold') and row.get('outcome') == 'served' and isinstance(row.get('waited_s'), (int, float)):
            waits.setdefault(row['unit'], collections.deque(maxlen=COLD_SAMPLES)).append(float(row['waited_s']))
    return waits


def own_service():
    """This process's service: its systemd unit (`<name>.service`, from its cgroup), or the
    launchd job it runs as (`launchd:<label>`, macOS sets XPC_SERVICE_NAME), or None."""
    try:
        with open('/proc/self/cgroup') as fh:
            path = fh.read().strip().splitlines()[-1].split(':', 2)[-1]
        last = path.split('/')[-1]
        if last.endswith('.service'):
            # A unit under a user's manager says so: it is restarted through that manager.
            if '/user@' in path:
                import pwd
                return f'user:{pwd.getpwuid(os.getuid()).pw_name}:{last}'
            return last
    except (OSError, KeyError):
        pass
    label = os.environ.get('XPC_SERVICE_NAME', '')
    return (f'launchd:{label}' if label and '.' in label and not label.startswith('application.')
            else None)


def footprints_path(config):
    """Where a node keeps its measured footprints (`footprints.FootprintStore`)."""
    if config.get('footprints_file'):
        return Path(config['footprints_file'])
    name = str(config.get('node_id') or config.get('kind')).replace('/', '-').replace(':', '-')
    return Path.home() / '.cache' / 'livestack' / f'footprints-{name}.jsonl'


def declared_vram(row):
    fp = row.get('footprint')
    if isinstance(fp, dict):
        return int(fp.get('vram_bytes') or 0)
    return int(fp or 0) if not isinstance(fp, bool) else 0


def with_need(row, needed, source='worker-need'):
    """`row` with its VRAM footprint raised to `needed`, labelled with where it came from:
    `worker-need` (a refused grant said so) or `measured-load` (the driver measured it)."""
    fp = row.get('footprint')
    row['footprint'] = {**(fp if isinstance(fp, dict) else {}), 'vram_bytes': int(needed)}
    row['footprint_source'] = source
    return row


class ProcessNode:
    def __init__(self, config):
        self.config = copy.deepcopy(config)
        self.card_problem = self._identify()
        self.refusal_delay_s = int(os.environ.get('LIVESTACK_REFUSAL_DELAY_S', '0'))
        self.refused_until = {}
        self.rows = {row['kind']: copy.deepcopy(row) for row in config['units']}
        lift_env_revisions(self.rows.values(), {**os.environ, **config.get('env', {})})
        if not self.rows or config['default_unit'] not in self.rows:
            raise ValueError('process_node_declared_default_required')
        # The unit whose warm is running now; reported per row as `loading`, so the
        # broker can tell a load still coming from one that ended without arriving.
        self.warming = None
        self.need_learned_at = 0.0
        # When this node last started a load, evicted a unit, or found one gone. A grant
        # describes the card when the broker answered; after a change here it is stale.
        self.residence_changed_at = 0.0
        # What each unit was measured to hold, per load and card layout, and what a worker
        # said it needs when it refused a grant (`footprints.py`). Samples taken under an
        # older declaration do not count against a new one.
        self.declared = {kind: declared_vram(row) for kind, row in self.rows.items()}
        self._load_footprints()
        self._migrate_needs()
        for kind in self.rows:
            self._apply_learned(kind)
        self._episode = None
        self.process = None
        self.resident = set()
        # One entry per admitted request, keyed by token, valued by the task
        # that owns the request. See `active`.
        self.holds = {}
        self.hold_units = {}
        self.explicit_holds = set()
        # What each open request asked for, by hold token, until `finish` records it; and the
        # log those records go to (`request_log`).
        self.asks = {}
        self.demand = request_log(self.config)
        # Every load, unload and periodic keep, with what the decision knew (`note_residency`).
        self.residency = request_log(self.config, '-residency')
        self._kept_noted = 0.0
        # What a caller that found the worker unloaded waited until it could be served, per
        # unit: published as `load.cold_start_s`, so a router can price a cold node.
        self.cold_waits = cold_waits_from(self.demand)
        self.last_used = time.monotonic()
        # Monotonic end of the last REAL served session since the worker started
        # (None until one ends). Drives the adaptive keep-warm window.
        self.last_served = None
        # Gaps (s) between consecutive served sessions, kept across worker stops: the
        # observed request pattern the adaptive keep-warm window is derived from.
        self.use_gaps = collections.deque(maxlen=16)
        self.last_session_end = None
        # Seconds the last admission that had to start the worker took; the
        # estimate clients are shown while the next cold start is in progress.
        self.last_warm_s = None
        self.lock = asyncio.Lock()
        # `proxy_timeout_s` bounds a call proxied to the worker (default 180 s). A FLUX.2
        # painting takes ~4 min after its load; at a fixed 180 s the facade cut it with
        # ReadTimeout and answered 500 (xc-tower-ubuntu 2026-12-02 12:33, the config said
        # 7200).
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(float(config.get('proxy_timeout_s', 180)),
                                                            connect=5), trust_env=False)
        self.worker_url = f"http://127.0.0.1:{config['worker_port']}"
        self.leases = {}
        self.control_headers = {}
        self.cgroup = None
        self.last_error = None
        self.last_child_report = {}
        self._memory = (0, None)
        self._busy = (-10.0, None)
        self._closed = False
        self.sessions = {}
        # The cards the running worker was started on (primary first), and what
        # the plan charged on each.
        self.devices = (self.config.get('device_id'),)
        self.shares = {}

    def _identify(self):
        """Settle which card(s) this node speaks for, from the driver (`settle_card`).

        Returns why no GPU work may start here (the card is gone, or the driver cannot be read),
        or None: `card_problem`, which `hold` reads and which is set only once the rest is.
        `renamed` maps a replaced card's id and uuid to the present card's, for the worker's
        environment. While the driver is unreadable `recheck_card` asks again."""
        config, machine = self.config, machine_name()
        problem, unreadable, renamed, replaced, cards, note = None, False, {}, None, None, None
        # A node that starts its worker on whichever of its cards the plan names
        # (`device_candidates`: "auto" = every card nvidia-smi sees, or a list of
        # {"id", "uuid"}). The plan, not this config, chooses the cards: no
        # CUDA_VISIBLE_DEVICES, no device_id. A node without it is pinned to its
        # one `device_id`, as before.
        declared = config.get('device_candidates')
        if declared:
            if 'CUDA_VISIBLE_DEVICES' in config.get('env', {}):
                raise ValueError('process_node_device_candidates_with_pinned_cuda_devices')
        if declared and declared != 'auto':
            cards = {c['id']: dict(c) for c in declared}
            if not cards:
                raise ValueError('process_node_no_candidate_devices')
            config.setdefault('device_id', next(iter(cards)))
        elif declared:
            state, found, detail = read_cards()
            if found:                   # else a hung driver would hang the inventory too
                try:
                    cards = {c['id']: c for c in gpu_inventory(machine)}
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    detail = f'inventory failed: {type(error).__name__}'
            if cards:
                if config.get('device_id') not in cards:
                    config['device_id'] = next(iter(cards))
            else:
                unreadable = state != 'none'
                problem = (f'NVIDIA driver cannot be read ({detail})' if unreadable
                           else 'no NVIDIA card in this host')
                config['device_id'] = f'{machine}/{NO_GPU}'
                note = f'{problem}; no GPU device advertised'
        else:
            old = config.get('device_id'), config.get('gpu_uuid')
            device, card, problem, note = settle_card(*old, (machine, machine.split('.')[0]))
            unreadable = bool(problem) and device == old[0]
            if note and not unreadable:
                config.update(device_id=device, gpu_uuid=card)
            if card and not problem:
                renamed = {k: v for k, v in zip(old, (device, card)) if k and k != v}
                replaced = old[0] if device != old[0] else None
        self.cards, self.renamed, self.replaced = cards, renamed, replaced
        self.card_unreadable = unreadable
        if note and note != getattr(self, '_card_note', None):
            log.warning('%s', note)
        self._card_note = note
        return problem

    def recheck_card(self):
        """Ask again after an unreadable driver (it may only have been slow at boot)."""
        problem = self._identify()
        self.devices = (self.config.get('device_id'),)
        if problem is None:
            if self.replaced:           # nothing learned on the old card
                self.rows = {row['kind']: copy.deepcopy(row) for row in self.config['units']}
                lift_env_revisions(self.rows.values(), {**os.environ, **self.config.get('env', {})})
            self._load_footprints()
            for kind in self.rows:
                self._apply_learned(kind)
            log.warning('NVIDIA driver reads again; serving on %s', self.devices[0])
        self.card_problem = problem

    def _load_footprints(self):
        """What was measured on the cards this node has now (never on one it had before)."""
        self.store = FootprintStore(footprints_path(self.config),
                                    cards=self.cards or [self.config.get('device_id')],
                                    replaced=self.replaced)

    def session(self, ident, resume=False):
        now=time.monotonic()
        self.sessions={k:v for k,v in self.sessions.items() if now-v['used']<300}
        if ident not in self.sessions or not resume:
            if len(self.sessions)>=128:raise RuntimeError('ASR session capacity exceeded')
            self.sessions[ident]={'frames':{},'bytes':0,'used':now,'final':None,'done':None,'start':None,'worker_pid':None}
        self.sessions[ident]['used']=now
        return self.sessions[ident]

    def cache_frame(self, session, frame):
        if frame[:4]!=b'BASR' or len(frame)<16:return
        seq=int.from_bytes(frame[8:16],'big')
        existing=session['frames'].get(seq)
        if existing is not None:
            if existing!=frame:raise RuntimeError('ASR sequence payload changed')
            return
        if (session['bytes']+len(frame)>64*1024*1024 or len(session['frames'])>=65536 or
                sum(s['bytes'] for s in self.sessions.values())+len(frame)>256*1024*1024):
            raise RuntimeError('ASR resume audio capacity exceeded')
        session['frames'][seq]=frame;session['bytes']+=len(frame);session['used']=time.monotonic()

    def _alive(self):
        if self.process is not None and self.process.returncode is not None:
            lost, self.resident = self.resident, set()
            if lost:
                self.note_residency('unload', lost, 'worker_exited')
            self.last_child_report = {}
            return False
        return self.process is not None

    async def _request(self, method, path, **kwargs):
        response = await self.http.request(method, self.worker_url + path, **kwargs)
        response.raise_for_status()
        return response.json()

    def card_env(self, devices, budgets):
        """The worker's view of the cards the plan gave it: CUDA ordinal i is
        devices[i] (by uuid, so PCI order and CUDA order cannot disagree), plus
        the device ids and what it may use on each, so the worker sizes itself
        to the grant instead of a hand-written per-card budget."""
        if self.cards is None:
            # Pinned, but its card was replaced: a worker whose own config file still names
            # the old one (imagegen) takes these over it.
            return {'LIVESTACK_DEVICE_ID': devices[0],
                    'LIVESTACK_DEVICE_IDS': json.dumps(list(devices))} if self.renamed else {}
        return {'CUDA_VISIBLE_DEVICES': ','.join(self.cards[d]['uuid'] for d in devices),
                'LIVESTACK_DEVICE_ID': devices[0],
                'LIVESTACK_DEVICE_IDS': json.dumps(list(devices)),
                'LIVESTACK_DEVICE_BUDGETS': json.dumps(
                    {d: dict((budgets or {}).get(d) or {}) for d in devices})}

    def assigned_worker_config(self):
        """`{env var: path}` of the worker config materialized for this start, or {}.

        A card-agnostic installation keeps its config as a template with
        `"cudaVisibleDevice": "assigned"` (livestack_node.installation). A worker that only
        knows pinned configs (drama3's installed polytts) refuses any card its config does not
        name, so for each start this writes the template with the card the plan assigned
        (`cudaVisibleDevice`, `deviceId`) and `assignedFrom` (the template's digest), and points
        the worker's config variable at that copy. Its job receipts still name one producer
        for every card (installation.configuration_sha256). Config:
        `assigned_worker_config: {"template": PATH, "env": "POLYTTS_MANAGED_JOBS_CONFIG"}`."""
        spec = self.config.get('assigned_worker_config')
        if not spec:
            return {}
        if self.cards is None or len(self.devices) != 1:
            raise RuntimeError('assigned_worker_config needs device_candidates and one card')
        template = json.loads(Path(spec['template']).read_text())
        if template.get('cudaVisibleDevice') != 'assigned':
            raise RuntimeError('assigned_worker_config template must say cudaVisibleDevice "assigned"')
        body = {k: v for k, v in template.items()
                if k not in ('cudaVisibleDevice', 'deviceId', 'installationDigest')}
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(',', ':'),
                                           ensure_ascii=False).encode()).hexdigest()
        if template.get('installationDigest') != digest:
            raise RuntimeError('assigned_worker_config template digest does not match it')
        device = self.devices[0]
        out = {**template, 'cudaVisibleDevice': self.cards[device]['uuid'], 'deviceId': device,
               'assignedFrom': digest}
        path = Path(spec['template']).with_name(
            Path(spec['template']).stem + '.assigned-' + device.rsplit('/', 1)[-1] + '.json')
        tmp = path.with_name(path.name + '.tmp')
        tmp.write_text(json.dumps(out, indent=2, ensure_ascii=False) + '\n')
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        return {spec['env']: str(path)}

    @staticmethod
    def _listener_pids(port: int) -> list[int]:
        port = int(port)
        found: set[int] = set()
        if sys.platform == 'linux':
            inodes = set()
            for name in ('tcp', 'tcp6'):
                try:
                    rows = Path('/proc/net/' + name).read_text().splitlines()[1:]
                except OSError:
                    continue
                for row in rows:
                    fields = row.split()
                    if len(fields) > 9 and fields[3] == '0A' and int(fields[1].rsplit(':', 1)[1], 16) == port:
                        inodes.add(fields[9])
            if not inodes:
                return []
            wanted = {'socket:[' + i + ']' for i in inodes}
            for entry in Path('/proc').iterdir():
                if not entry.name.isdigit():
                    continue
                pid = int(entry.name)
                if pid == os.getpid():
                    continue
                try:
                    for fd in (entry / 'fd').iterdir():
                        try:
                            if os.readlink(fd) in wanted:
                                found.add(pid)
                                break
                        except OSError:
                            continue
                except OSError:
                    continue
        elif sys.platform == 'darwin':
            p = subprocess.run(['/usr/sbin/lsof', '-nP', f'-iTCP:{port}', '-sTCP:LISTEN', '-t'],
                               capture_output=True, text=True, timeout=5)
            for line in p.stdout.splitlines():
                line = line.strip()
                if line.isdigit() and int(line) != os.getpid():
                    found.add(int(line))
        return sorted(found)

    @staticmethod
    def _process_cmdline(pid: int) -> str:
        if sys.platform == 'linux':
            try:
                raw = Path(f'/proc/{pid}/cmdline').read_bytes()
                return ' '.join(part.decode(errors='replace') for part in raw.split(b'\0') if part)
            except OSError:
                return ''
        p = subprocess.run(['ps', '-p', str(pid), '-o', 'command='],
                           capture_output=True, text=True, timeout=5)
        return p.stdout.strip()

    async def _reap_orphan_worker(self) -> list[int]:
        """Clear a leftover worker from an earlier facade life still bound to
        `worker_port` before spawning a replacement.

        Workers run in their own session (`start_new_session=True`), so an
        abrupt facade death (launchd SIGKILL, power loss, overlap during
        restart) leaves the worker holding the internal port; every new worker
        then dies on bind and the facade looks cold/broken. Reap ONLY a process
        whose command line runs this node's configured worker script, and never
        its own process group. A foreign listener raises instead of being
        killed."""
        port = int(self.config['worker_port'])
        argv = list(self.config.get('argv') or [])
        script = Path(argv[1]).name if len(argv) > 1 and not str(argv[1]).startswith('-') else Path(argv[0] or '').name
        reaped: list[int] = []
        deadline = time.monotonic() + 25
        while True:
            pids = await asyncio.to_thread(self._listener_pids, port)
            own_pid = self.process.pid if self.process is not None and self._alive() else None
            pids = [p for p in pids if p != own_pid]
            if not pids:
                return reaped
            if time.monotonic() >= deadline:
                raise RuntimeError('process_node_worker_port_still_occupied')
            for pid in pids:
                cmd = await asyncio.to_thread(self._process_cmdline, pid)
                if not script or script not in cmd:
                    raise RuntimeError(f'process_node_worker_port_occupied_by_foreign_pid:{pid}')
                try:
                    pgid = os.getpgid(pid)
                except ProcessLookupError:
                    continue
                if pgid == os.getpgrp():
                    raise RuntimeError('process_node_refuses_to_signal_own_process_group')
                log.warning('reaping orphaned worker pid=%s pgid=%s holding worker_port=%s',
                            pid, pgid, port)
                try:
                    os.killpg(pgid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            await asyncio.sleep(0.1)
            grace_until = time.monotonic() + min(8.0, float(self.config.get('stop_timeout', 15)))
            while time.monotonic() < grace_until:
                left = await asyncio.to_thread(self._listener_pids, port)
                if not any(p in left for p in pids):
                    break
                await asyncio.sleep(0.1)
            left = await asyncio.to_thread(self._listener_pids, port)
            for pid in pids:
                if pid in left:
                    try:
                        pgid = os.getpgid(pid)
                        if pgid != os.getpgrp():
                            os.killpg(pgid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            free_until = time.monotonic() + 5
            while time.monotonic() < free_until:
                left = await asyncio.to_thread(self._listener_pids, port)
                if not left:
                    reaped.extend(pids)
                    break
                await asyncio.sleep(0.1)
            else:
                raise RuntimeError('process_node_worker_port_still_occupied')

    async def _start(self, budgets=None):
        if self._alive():
            return
        if self.process is not None:
            await self._stop('worker_exited')
        await self._reap_orphan_worker()
        env = {**os.environ, **self.config.get('env', {}),
               **self.card_env(self.devices, budgets), **self.assigned_worker_config(),
               'LIVESTACK_REGISTER': '0', 'LIVESTACK_MESH_ENABLED': '0',
               'POLYASR_WARM_ON_START': '0', 'POLYTTS_WARM_ON_START': '0',
               'YAKGRID_LLM_WARM_ON_START': '0', 'LIVESTACK_LISTEN_HOST':'127.0.0.1'}
        env = {k: self.renamed.get(v, v) for k, v in env.items()}
        preexec = None
        if self.config.get('require_cgroup'):
            if sys.platform != 'linux':
                raise RuntimeError('process_node_linux_cgroup_required')
            relative = next(row[3:] for row in Path('/proc/self/cgroup').read_text().splitlines()
                            if row.startswith('0::'))
            parent = Path('/sys/fs/cgroup') / relative.lstrip('/')
            group = parent / 'yakgrid-gpu-worker'
            group.mkdir(exist_ok=True)
            if not (group / 'cgroup.kill').exists():
                raise RuntimeError('process_node_cgroup_kill_required')
            self.cgroup = group
            procs = str(group / 'cgroup.procs')
            def enter_cgroup():
                fd = os.open(procs, os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
            preexec = enter_cgroup
        self.process = await asyncio.create_subprocess_exec(
            *self.config['argv'], env=env, cwd=self.config.get('cwd'),
            start_new_session=True, preexec_fn=preexec)
        deadline = time.monotonic() + self.config.get('start_timeout', 90)
        while time.monotonic() < deadline:
            if not self._alive():
                raise RuntimeError('process_node_worker_exited_during_start')
            try:
                await self._request('GET', '/livestack/residence', timeout=2)
                if self.config.get('verify_loopback',True):
                    await self._verify_listener()
                return
            except (httpx.HTTPError, ValueError):
                await asyncio.sleep(.1)
        await self._stop('start_deadline')
        raise RuntimeError('process_node_worker_start_deadline')

    async def _verify_listener(self):
        port = self.config['worker_port']
        if sys.platform=='linux':
            found=[]
            for name in ['tcp','tcp6']:
                for row in Path('/proc/net/'+name).read_text().splitlines()[1:]:
                    fields=row.split();address,number=fields[1].split(':')
                    if int(number,16)==port and fields[3]=='0A':found.append(address)
            if not found or any(a not in ['0100007F','00000000000000000000000001000000'] for a in found):
                raise RuntimeError('process_node_worker_must_listen_on_loopback')
        elif sys.platform=='darwin':
            p=await asyncio.create_subprocess_exec('/usr/sbin/lsof','-nP',f'-iTCP:{port}',
                '-sTCP:LISTEN','-Fn',stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
            raw,_=await p.communicate();names=[r[1:] for r in raw.decode().splitlines() if r.startswith('n')]
            if not names or any(not n.startswith(('127.0.0.1:','[::1]:')) for n in names):
                raise RuntimeError('process_node_worker_must_listen_on_loopback')

    async def _stop(self, reason='stopped', **facts):
        child = self.process
        if child is None:
            return
        if self.resident:
            self.note_residency('unload', self.resident, reason, **facts)
        deadline = time.monotonic() + self.config.get('stop_timeout', 15)
        if self.cgroup is not None:
            # The delegated group is created by this facade, never a caller path.
            for pid in (self.cgroup / 'cgroup.procs').read_text().split():
                try: os.kill(int(pid), signal.SIGTERM)
                except ProcessLookupError: pass
            while time.monotonic() < deadline:
                if 'populated 0' in (self.cgroup / 'cgroup.events').read_text(): break
                await asyncio.sleep(.05)
            if 'populated 1' in (self.cgroup / 'cgroup.events').read_text():
                (self.cgroup / 'cgroup.kill').write_text('1')
            for _ in range(100):
                if 'populated 0' in (self.cgroup / 'cgroup.events').read_text(): break
                await asyncio.sleep(.05)
            else:
                raise RuntimeError('process_node_descendants_not_settled')
        else:
            try: os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError: pass
        try:
            await asyncio.wait_for(child.wait(), max(.1, deadline-time.monotonic()))
        except asyncio.TimeoutError:
            try: os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError: pass
            await asyncio.wait_for(child.wait(), 5)
        # The kernel has now destroyed the worker's accelerator contexts.
        self.process = None
        self.resident.clear()
        self.last_child_report = {}
        self.last_error = None
        self.last_served = None
        if self.cgroup is not None:
            self.cgroup.rmdir()
            self.cgroup = None

    async def _refresh(self):
        if not self._alive():
            return
        try:
            report = await self._request('GET', '/livestack/residence', timeout=2)
            self.last_child_report = report
            now_resident = {r['kind'] for r in report.get('units', []) if r.get('resident')}
            if self.resident - now_resident:
                self.residence_changed_at = time.monotonic()
                self.note_residency('unload', self.resident - now_resident, 'worker_dropped')
            self.resident = now_resident
            self.last_error = None
        except (httpx.HTTPError, ValueError):
            # A slow/unknown worker isn't an empty device. Keep the last known
            # residents busy until the kernel proves that this process died.
            self.last_error = 'worker_state_unknown'

    def note_hold(self, token, unit=None, owner=None, explicit=False):
        if not token:
            return token
        if token not in self.holds:
            self.holds[token] = owner if owner is not None else asyncio.current_task()
        self.hold_units[token] = unit
        if explicit:
            self.explicit_holds.add(token)
        return token

    def _forget_hold(self, token):
        self.hold_units.pop(token, None)
        self.explicit_holds.discard(token)

    @property
    def active(self):
        """Requests in flight. Task-owned holds also end when their owner task ends;
        explicit-lifecycle holds are returned by their ASGI/WS `finally`."""
        for token, owner in list(self.holds.items()):
            if token not in self.explicit_holds and hasattr(owner, 'done') and owner.done():
                del self.holds[token]
                self._forget_hold(token)
                self._log_ask(self.asks.pop(token, None), 'abandoned')
                log.warning('released a hold whose request ended without returning it')
        return len(self.holds)

    def _prune_leases(self):
        now = time.monotonic()
        self.leases = {k:v for k,v in self.leases.items() if v['deadline'] > now}

    def _unit_protected(self, unit):
        self.active
        self._prune_leases()
        if any(self.hold_units.get(t) == unit for t in self.holds):
            return True
        if any(l.get('unit') == unit for l in self.leases.values()):
            return True
        return any(r.get('busy') and (r.get('kind') == unit or not r.get('kind'))
                   for r in self.last_child_report.get('units', []))

    def _protected(self):
        self._prune_leases()
        return self.active or bool(self.leases) or any(
            r.get('busy') for r in self.last_child_report.get('units', []))

    def hold(self):
        """Why this node must admit nothing now: the operator's static `admission_hold`, else the
        host's durable health gate, else a card that is gone or cannot be read. None admits."""
        return self.config.get('admission_hold') or host_health_hold(
            self.config.get('host_health_file') or os.environ.get('LIVESTACK_HOST_HEALTH_FILE')
            or '/etc/yakgrid/host-health.json') or self.card_problem

    def owns(self, devices):
        """Can this node start its worker on `devices`?"""
        cards = self.cards or {self.config.get('device_id'): {}}
        return bool(devices) and all(d in cards for d in devices) and len(set(devices)) == len(devices)

    async def warm(self, unit, headers=None, budget=None, devices=None, budgets=None, shares=None):
        if (hold := self.hold()):raise HTTPException(503,hold)
        if unit not in self.rows:
            raise HTTPException(400, 'unknown managed unit')
        async with self.lock:
            return await self._warm_locked(unit, headers, budget, devices, budgets, shares)

    async def _warm_locked(self, unit, headers=None, budget=None, devices=None, budgets=None,
                           shares=None):
        """Make `unit` resident, on `devices` when the plan names cards. The caller holds self.lock."""
        await self._refresh()
        devices = tuple(devices or self.devices)
        if not self.owns(devices):
            raise HTTPException(409, 'wrong provider device')
        if unit in self.resident and devices == self.devices:
            self.last_used = time.monotonic()
            return {'resident':sorted(self.resident),'device':self.devices[0]}
        if self._protected():
            raise HTTPException(409, 'worker is busy; retry admission')
        if headers: self.control_headers = headers
        # A load may evict this worker's other units (polyasr's single executor drops
        # align to load diarize), so it changes residence even if it then fails.
        self.residence_changed_at = time.monotonic()
        if devices != self.devices and self._alive():
            await self._stop('moved')      # the plan moved it: a worker's cards are fixed at start
        self.devices = devices
        self.shares = {d: dict(b) for d, b in (shares or {}).items()} if len(devices) > 1 else {}
        self.warming = unit
        warm_t0 = time.monotonic()
        before = set(self.resident)
        try:
            await self._start(budgets or ({devices[0]: budget} if budget else None))
            result = await self._request('POST', '/livestack/model/warm',
                json={'unit':unit,'device':self.devices[0], **({'budget':budget} if budget else {})},
                headers=self.control_headers, timeout=self.config.get('warm_timeout',600))
            if unit not in result.get('resident', []):
                raise RuntimeError('worker_did_not_acknowledge_residency')
            # A load reaching here was NOT resident at entry (`unit in self.resident`
            # returned early above): record it as a real cold start for this unit
            # even when the broker pre-warmed before `begin` (`ask['cold']` False).
            self.cold_waits.setdefault(unit, collections.deque(maxlen=COLD_SAMPLES)).append(
                round(time.monotonic() - warm_t0, 3))
            self.resident = set(result['resident'])
            self.note_residency('load', [unit], 'requested', load_s=round(time.monotonic() - warm_t0, 3),
                                displaced=sorted(before - self.resident))
            self.last_used = time.monotonic()
            return result
        except BaseException as exc:
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 507:
                try: needs = exc.response.json()['detail']['needs']
                except (ValueError, KeyError, TypeError): needs = None
                if needs: self.learn_need(unit, needs)
            self.note_residency('load_failed', [unit], type(exc).__name__,
                                load_s=round(time.monotonic() - warm_t0, 3))
            if not self._protected(): await self._stop('load_failed')
            raise
        finally:
            self.warming = None

    def measure_vram(self):
        """{device_id: bytes} the worker's process tree holds on each card now, measured
        by the driver; {} when it cannot be read (no worker, no cards, no nvidia-smi)."""
        if not self._alive():
            return {}
        if self.cards is None and len(self.devices) != 1:
            return {}
        try:
            pids = process_tree(self.process.pid)
            if self.cards is None:
                # A single-card node: whatever its worker holds on a GPU is on its one card.
                # Before this, single-card nodes measured nothing, so qwen on zz-leaky (declared
                # 8.7 GB, holding 8.97 GiB) never learned its footprint (2026-12-03).
                total = sum(used for pid, used, _ in gpu_process_memory() if pid in pids)
                return {self.devices[0]: total} if total else {}
            by_uuid = {c['uuid']: d for d, c in self.cards.items()}
            held = {}
            for pid, used, uuid_ in gpu_process_memory():
                if pid in pids and uuid_ in by_uuid:
                    held[by_uuid[uuid_]] = held.get(by_uuid[uuid_], 0) + used
            return held
        except Exception:
            return {}

    def note_measured_hold(self):
        """MEASURED FOOTPRINTS (openspec yakgrid-fleet-units-measured-footprints-drain, tasks
        1.1-1.3): while a unit is resident, what its worker holds on each card is read from the
        driver and kept as this load's per-card peak. The split's shares report that peak (never
        less than the grant's share). A peak above the unit's figure for this card layout is a
        sample at once (the footprint grows); otherwise the load's peak becomes one sample when
        it ends (`_end_episode`), so a footprint comes down only after several smaller loads.
        FLUX depth declared 38 GB and held 41.5 GB across two cards (2026-12-02): the 6.2 GiB it
        held beyond its share showed as a foreign tenant."""
        if len(self.resident) != 1:
            return
        unit = next(iter(self.resident))
        now = time.monotonic()
        if now - getattr(self, '_measured_at', 0.0) < 10:
            return
        self._measured_at = now
        held = self.measure_vram()
        if not held:
            return
        self.held_now = (unit, held)
        ep = self._episode_for(unit)
        for d, b in held.items():
            ep['peak'][d] = max(ep['peak'].get(d, 0), b)
        peak = ep['peak']
        if len(self.devices) > 1:
            self.shares = {d: {**dict(self.shares.get(d) or {}),
                               'vram_bytes': max(float((self.shares.get(d) or {}).get('vram_bytes', 0)),
                                                 float(peak.get(d, 0)))}
                           for d in self.devices}
        total = sum(peak.values())
        fig = self.store.figure(unit, len(self.devices), self.declared[unit])
        if fig is None or total > fig['vram_bytes'] + MEASURE_TOLERANCE_BYTES:
            self._sample(unit, ep)

    def note_host_peak(self, unit, mem):
        """This load's peak RESIDENT host memory (no swap) and pinned bytes; a peak above the
        unit's figure is a sample at once."""
        ep = self._episode_for(unit)
        ep['ram'] = max(ep['ram'], int(mem['resident']))
        ep['pinned'] = max(ep['pinned'], int(mem['pinned']))
        fig = self.store.figure(unit, len(self.devices), self.declared[unit]) or {}
        if (ep['ram'] > int(fig.get('ram_bytes') or 0) + MEASURE_TOLERANCE_BYTES or
                ep['pinned'] > int(fig.get('pinned_bytes') or 0) + MEASURE_TOLERANCE_BYTES):
            self._sample(unit, ep)

    def _episode_for(self, unit):
        """The load being measured: one unit on one card layout until it leaves."""
        key = (unit, tuple(self.devices))
        if self._episode is None or self._episode['key'] != key:
            self._end_episode()
            self._episode = {'key': key, 'peak': {}, 'ram': 0, 'pinned': 0, 'sampled': None}
        return self._episode

    def _end_episode(self):
        """A load is over: its peak is one sample (unless it already was, unchanged)."""
        ep, self._episode = self._episode, None
        if ep is not None and (ep['peak'] or ep['ram']):
            self._sample(ep['key'][0], ep, final=True)

    def _sample(self, unit, ep, final=False):
        cards = len(ep['key'][1])
        vram = int(sum(ep['peak'].values()))
        now = (vram, ep['ram'], ep['pinned'])
        if final and ep['sampled'] == now:
            return
        ep['sampled'] = now
        self.store.append(unit, cards, vram_bytes=vram,
                          per_card=sorted(ep['peak'].values(), reverse=True),
                          ram_bytes=ep['ram'], pinned_bytes=ep['pinned'],
                          source='measured-load', declared=self.declared[unit],
                          devices=ep['key'][1])
        self._apply_learned(unit)

    def _apply_learned(self, unit):
        """The unit's footprint: the largest figure over its layouts when above the
        declaration, labelled with where it came from (`measured-load`, `worker-need`)."""
        figs = self.store.shapes(unit, self.declared[unit])
        top = max(figs.values(), key=lambda f: f['vram_bytes'], default=None)
        row = self.rows[unit]
        if top and top['vram_bytes'] > self.declared[unit] + (
                0 if top['source'] == 'worker-need' else MEASURE_TOLERANCE_BYTES):
            if top['vram_bytes'] > declared_vram(row):
                log.warning('unit %s footprint %d bytes (%s; declared %d)', unit,
                            top['vram_bytes'], top['source'], self.declared[unit])
            with_need(row, top['vram_bytes'], top['source'])

    def _migrate_needs(self):
        """Move a pre-store `needs-<node>.json` into the store once (clean break after)."""
        old = needs_path(self.config)
        try:
            entries = json.loads(old.read_text())
        except (OSError, ValueError):
            return
        for kind, e in (entries or {}).items():
            if kind not in self.rows or not isinstance(e, dict):
                continue
            declared = int(e.get('declared') or 0)
            for cards, v in (e.get('shapes') or {}).items():
                self.store.append(kind, int(cards), vram_bytes=int(v.get('vram_bytes') or 0),
                                  per_card=v.get('per_card'), ram_bytes=int(e.get('ram_bytes') or 0),
                                  pinned_bytes=int(e.get('pinned_bytes') or 0),
                                  source='measured-load', declared=declared)
            if int(e.get('vram_bytes') or 0) > declared:
                self.store.append(kind, 0, vram_bytes=int(e['vram_bytes']),
                                  ram_bytes=int(e.get('ram_bytes') or 0),
                                  pinned_bytes=int(e.get('pinned_bytes') or 0),
                                  source=e.get('source', 'worker-need'), declared=declared)
        try:
            old.rename(old.with_name(old.name + '.migrated'))
        except OSError:
            pass

    def learn_need(self, unit, needs, source='worker-need'):
        """The worker refused a grant as too small and said what the unit needs: a sample of
        this card layout, which raises the unit's footprint (never lowers it), so the broker
        plans the next grant for the real need, kept across restarts. Returns whether it rose.

        xc-tower-ubuntu 2026-12-02: FLUX.2 depth declared 38 GB; its worker needs the 36.4 GB
        transformer plus a margin on each card. Every split planned for 38 GB was refused
        after a 7-minute load, and the retry was granted the same split again."""
        needed = int((needs or {}).get('vram_bytes') or 0)
        if needed <= declared_vram(self.rows[unit]):
            return False
        self.store.append(unit, len(self.devices), vram_bytes=needed, source=source,
                          declared=self.declared[unit], devices=self.devices)
        self._apply_learned(unit)
        self.need_learned_at = time.monotonic()
        log.warning('unit %s needs %d bytes of VRAM (declared %d): planning for that from now on',
                    unit, needed, self.declared[unit])
        return True

    async def evict(self, unit, headers=None):
        async with self.lock:
            await self._refresh()
            if self._protected():
                self.note_residency('keep', [unit], 'eviction_refused_busy')
                raise HTTPException(409, 'active work or lease protects worker')
            if self._alive() and unit in self.resident:
                self.residence_changed_at = time.monotonic()
                result = await self._request('POST', '/livestack/model/evict',
                    json={'unit':unit},headers=headers or self.control_headers,timeout=60)
                self.resident = set(result['resident'])
                if unit in self.resident: raise HTTPException(409, 'worker refused eviction')
                self.note_residency('unload', [unit], 'evicted')
            if not self.resident: await self._stop('evicted')
            return {'resident':sorted(self.resident),'worker_running':self._alive()}

    async def sweep(self):
        async with self.lock:
            await self._refresh()
            if (self._alive() and not self._protected() and
                    time.monotonic()-self.last_used >= self.keep_warm_window()):
                await self._stop('idle', alternatives=['keep', 'unload'])
            elif time.monotonic() - self._kept_noted >= RESIDENCY_NOTE_S:
                self._kept_noted = time.monotonic()
                if self._alive() and self.resident:
                    busy = self._protected()
                    self.note_residency('keep', self.resident, 'busy' if busy else 'within_window',
                                        **({} if busy else {'alternatives': ['keep', 'unload']}))
                else:
                    self.note_residency('absent', [], 'not_loaded')

    def keep_warm_window(self):
        """Seconds a worker may sit idle before the sweep stops it.

        `idle_seconds` (default 60) is the floor. `keep_warm_after_use_s`
        (unset = adaptive, `observed_return_s`; 0 = off) lengthens the window
        only for a worker that has served a real session since it started, so
        a person who just dictated is not charged a cold start for pausing,
        while a worker warmed speculatively (a probe, a login-time open) is
        still released at the floor. `keep_warm_max_s` bounds it (default
        900). It is not a pin: the planner's `evict` ignores it, so a unit
        still yields to a real demand for the device.
        """
        floor = self.config.get('idle_seconds', 60)
        cap = self.config.get('keep_warm_max_s', 900)
        if self.last_served is None:
            return floor
        after_use = self.config.get('keep_warm_after_use_s')
        if after_use is None:
            after_use = self.observed_return_s(cap)
        if not after_use:
            return floor
        return max(floor, min(after_use, cap))

    def observed_return_s(self, cap):
        """The adaptive default when `keep_warm_after_use_s` is unset: how long this
        node's users have taken to come back, from the gaps between its served
        sessions. The window covers three returns in four (p75) when that fits
        under `keep_warm_max_s`; a sparser pattern (or fewer than three gaps
        seen) keeps the floor, since staying warm would rarely meet the next
        request. Set `keep_warm_after_use_s` to 0 to turn it off.

        Why: cn dictation, 2026-12-03. Requests came minutes apart, the 60 s
        floor evicted Qwen3-ASR between nearly every one of them, and each
        dictation paid a cold load (the phone showed the engine as offline
        while it loaded)."""
        gaps = sorted(self.use_gaps)
        if len(gaps) < 3:
            return 0
        p75 = gaps[min(len(gaps) - 1, (3 * len(gaps)) // 4)]
        return p75 if p75 <= cap else 0

    def _broker_headers(self):
        headers = {}
        if self.config.get('broker_token_file'):
            headers['Authorization'] = 'Bearer ' + Path(self.config['broker_token_file']).read_text().strip()
        return headers

    async def device_busy(self):
        """Why this node's device cannot take a request right now, or None.

        An exclusive device lease (an image job that owns both GPUs for tens of
        minutes) makes every admission here fail. Without saying so the node
        stayed `ready: true` and `/health` stayed 200, so clients kept choosing
        it, opened a session, and were refused (observed 2026-11-04: every
        dictation probe on node-a refused for a day while the roster
        called it ready). A read-only look at the broker's lease ledger lets the
        node say so before a session is spent on it. Unknown (broker
        unreachable) is None: never claim a fault we did not observe."""
        if self.config.get('device_busy_check', True) is False or self._alive():
            return None
        now = time.monotonic()
        # One lookup at a time: callers arriving while it runs get the last answer (a slow
        # broker must not collect a pile of these; see the broker's `_capability_of`).
        if now - self._busy[0] >= 3 and not getattr(self, '_busy_probing', False):
            self._busy_probing = True
            value = None
            try:
                broker = self.config.get('broker_url', 'http://127.0.0.1:8799').rstrip('/').split(',')[0]
                # The broker's own lease list, never `/fleet`: `/fleet` probes every node's
                # capability, which asked `/fleet` again. On xc-tower-ubuntu, 2026-12-03, that
                # loop held every broker worker thread and drains and admissions waited minutes.
                r = await self.http.get(broker+'/yakgrid/device-leases',
                                        headers=self._broker_headers(), timeout=3)
                if r.status_code == 404:   # a broker older than the endpoint
                    r = await self.http.get(broker+'/fleet', headers=self._broker_headers(), timeout=3)
                r.raise_for_status()
                out = r.json().get('out_of_service') or {}
                if self.devices and all(d in out for d in self.devices):
                    value = f"device {out[self.devices[0]]}"
                for lease in r.json().get('device_leases', []):
                    if (lease.get('device_id') in self.devices and
                            lease.get('state') in ('draining', 'exclusive', 'expired_draining')):
                        value = f"device held exclusively by {lease.get('owner','another workload')}"
                        break
            except Exception: value = None
            finally: self._busy_probing = False
            self._busy = (now, value)
        return self._busy[1]

    async def admit(self, unit, wait_s=0, device_lease_ids=None):
        broker = self.config.get('broker_url', 'http://127.0.0.1:8799')
        headers = self._broker_headers()
        # How long the broker may hold the request for room instead of refusing on the
        # first pass: the caller's own `yakgrid_wait_s` (`patience`), else the node's
        # `admit_wait_s` (a residency floor lapses in seconds). Explicit 0 means ask now.
        wait_s = float(self.config.get('admit_wait_s', 0) or 0) if wait_s is None else float(wait_s)
        payload = {'kind':unit,'owner':'inference:'+self.config['node_id'],
                   'id':_ADMIT_ID.get() or uuid.uuid4().hex, **({'wait_s':wait_s} if wait_s > 0 else {})}
        if device_lease_ids:
            # The caller holds whole-device leases for this unit (an image ingress); the
            # broker admits only their owner onto those devices, so admit as that owner.
            payload.update(owner=self.config['device_lease_owner'], device_lease_ids=device_lease_ids)
        response = await self.http.post(broker.rstrip('/')+'/admit', json=payload,
            headers=headers,timeout=self.config.get('warm_timeout',600)+wait_s)
        response.raise_for_status()
        return {'request_id': payload['id'], **response.json()}

    async def begin(self, unit, owner=None, wait_s=None, device_lease_ids=None, purpose='real',
                    request_id=None, client_region=None):
        """Admit one request; returns the hold token to hand to `finish`.

        `owner` is the task whose end ends the request (default: the caller's). `wait_s`
        is how long the caller can wait for the device (`yakgrid_wait_s`); `None` (omitted)
        uses the node's `admit_wait_s` config while explicit `0` asks immediately.
        `device_lease_ids` the exclusive-device leases it holds (`X-YakGrid-Device-Lease`).
        `purpose` is `real` or `probe`: a health probe is served like anyone, and is not a
        sign that anyone wants the unit. `request_id` and `client_region` are only recorded."""
        # WS sessions call `begin` without `wait_s`; resolve the node's `admit_wait_s`
        # here too so the demand log, broker ask and local retry window share one budget.
        wait_s = float(self.config.get('admit_wait_s', 0) or 0) if wait_s is None else float(wait_s)
        ask = {'ts': time.time(), 'began': time.monotonic(), 'unit': unit, 'purpose': purpose,
               'budget_s': wait_s if wait_s > 0 else None, 'cold': not self._alive(),
               'request_id': request_id, 'client_region': client_region,
               'admit_id': uuid.uuid4().hex}
        _ADMIT_ID.set(ask['admit_id'])
        idle_since = self.last_used
        try:
            token = await self._admit_and_warm(unit, owner, wait_s, device_lease_ids)
        except asyncio.CancelledError:
            # The caller left while it was still waiting: how long it lasted is the most
            # direct evidence there is of its patience.
            self._log_ask(ask, 'gave_up')
            raise
        except HTTPException as exc:
            self._log_ask(ask, 'refused', str(exc.detail))
            raise
        except Exception as exc:
            self._log_ask(ask, 'refused', type(exc).__name__)
            raise
        ask['waited_s'] = time.monotonic() - ask['began']
        if ask['cold']:
            self.cold_waits.setdefault(unit, collections.deque(maxlen=COLD_SAMPLES)).append(ask['waited_s'])
        self.asks[token] = ask
        if purpose == 'probe' and self.last_served is not None:
            # People keep a worker warm; a probe every five minutes must not (the Mac's speech
            # monitor, 2026-12-10, under a ten-minute window, would have kept it loaded all day).
            self.last_used = idle_since
        return token

    def note_residency(self, action, units, reason, **facts):
        """One record per residency decision, for replaying other policies later (openspec
        `yakgrid-learns-who-is-waiting`): what was done to which units, why, and the state it
        was decided on. `alternatives` is set where this node itself chose; the rule is
        deterministic, so `probability` is 1 until a policy explores. Never raises."""
        try:
            now = time.monotonic()
            seen, memory = self._memory
            free = ((memory or {}).get('free') or {}).get('vram_bytes')
            self.residency.record(
                ts=round(time.time(), 3), node=self.config.get('node_id'), action=action,
                units=sorted(units), reason=reason, resident=sorted(self.resident),
                devices=list(self.devices), active=self.active, leases=len(self.leases),
                idle_s=round(now - self.last_used, 1), window_s=self.keep_warm_window(),
                since_real_use_s=(None if self.last_session_end is None
                                  else round(now - self.last_session_end, 1)),
                free_vram_bytes=free, memory_age_s=None if free is None else round(now - seen, 1),
                policy='idle-window@1', probability=1, **facts)
        except Exception as exc:
            log.warning('residency log: %s', exc)

    def _log_ask(self, ask, outcome, why=None):
        """One record per request: what it would wait, what it waited, how it ended. Bounded
        and off the request path (`RequestLog`); no caller identity, and no content."""
        if ask is None:
            return
        now = time.monotonic()
        waited = ask.get('waited_s')
        self.demand.record(
            ts=round(ask['ts'], 3), node=self.config.get('node_id'), unit=ask['unit'],
            purpose=ask['purpose'], outcome=outcome, cold=ask['cold'],
            wait_budget_s=ask['budget_s'],
            request_id=ask['request_id'], admit_id=ask['admit_id'], client_region=ask['client_region'],
            waited_s=round(now - ask['began'] if waited is None else waited, 3),
            held_s=None if waited is None else round(now - ask['began'] - waited, 3),
            **({'why': why[:200]} if why else {}))

    async def _admit_and_warm(self, unit, owner, wait_s, device_lease_ids):
        if (hold := self.hold()):raise HTTPException(503,hold)
        # Crucially outside self.lock: the broker dispatches /model/warm back
        # to this listener before acknowledging the grant.
        began = time.monotonic()
        cold = not self._alive()
        # Separate callers can immediately retry a refused cold model. Keep the
        # deadline per declared unit. Never short-circuit a lease or a waiting ask.
        immediate = not wait_s and not device_lease_ids and unit not in self.resident
        if immediate and self.refused_until.get(unit, 0) > began:
            import math
            delay = math.ceil(self.refused_until[unit] - began)
            raise HTTPException(503, 'YakGrid admission cooling down after refusal',
                                headers={'Retry-After': str(delay)})
        # A grant whose provider then fails to warm (its load ran out of GPU memory
        # because the card filled between plan and load, or the broker granted a
        # worker this facade had reclaimed) is asked for again: this node now
        # reports the unit absent, so the broker plans the room and the warm afresh.
        # Only past `grant_retry_s` is it a 503 (xc-tower-ubuntu 2026-12-02: FLUX
        # depth OOM'd on a card flash_next and drama3 held, and a painting was
        # refused "grant did not warm this provider" twice with the card then free).
        deadline = time.monotonic() + max(float(self.config.get('grant_retry_s', 300) or 0),
                                          float(wait_s or 0))
        failure = None
        # One id for every ask this request makes, named in each refusal so it can be
        # found in the broker's journal and decisions.
        rid = _ADMIT_ID.get() or uuid.uuid4().hex
        _ADMIT_ID.set(rid)
        while True:
            asked = time.monotonic()
            try: decision = await (self.admit(unit, wait_s, device_lease_ids)
                                    if (wait_s or device_lease_ids) else self.admit(unit))
            except Exception as exc:
                log.warning('admission failed: broker request raised %s', type(exc).__name__)
                if isinstance(exc, httpx.TransportError) and time.monotonic() < deadline:
                    # The broker is not answering for a moment (its restart): ask again
                    # within the window. 2026-12-02, a FLUX painting's round 3 was refused
                    # "YakGrid admission unavailable" this way.
                    await asyncio.sleep(GRANT_RETRY_POLL_S)
                    continue
                raise HTTPException(503,f'YakGrid admission unavailable (request {rid})') from None
            granted = tuple(decision.get('devices') or (decision.get('device_id'),))
            if (decision.get('granted') is not True or decision.get('degraded') or
                    granted[0] != decision.get('device_id') or not self.owns(granted)):
                why = decision.get('defer_reason') or decision.get('reason')
                log.warning('admission refused: granted=%r degraded=%r device_match=%r reason=%r',
                            decision.get('granted'), decision.get('degraded'),
                            self.owns(granted), why)
                # A broker restart can finish while we retry. Our own restart waits
                # for these HTTP requests to exit, so give the retry to the caller.
                target = decision.get('draining_node')
                if target and decision.get('draining'):
                    here = self.config.get('announce_url', f"http://127.0.0.1:{self.config['port']}/livestack")
                    if target.rstrip('/') == here.rstrip('/'):
                        retry = max(1, int(decision.get('retry_after_s') or 5))
                        raise HTTPException(503, f'YakGrid node draining (request {rid})',
                                            headers={'Retry-After':str(retry)})
                if failure is not None and time.monotonic() < deadline:
                    await asyncio.sleep(GRANT_RETRY_POLL_S)
                    continue                    # still making room after a failed warm
                if decision.get('degraded') and time.monotonic() < deadline:
                    # The broker could not plan this pass (a fault, not a refusal: on
                    # 2026-12-04 an evict made for a FLUX painting timed out) and said so.
                    # Ask again within the window rather than refuse a caller that can wait.
                    await asyncio.sleep(GRANT_RETRY_POLL_S)
                    continue
                if decision.get('retry_after_s') and time.monotonic() < deadline:
                    # The broker is draining for a restart: it says when to ask again.
                    await asyncio.sleep(min(float(decision['retry_after_s']), 30.0))
                    continue
                if immediate and self.refusal_delay_s > 0 and unit in self.rows and not decision.get('degraded'):
                    self.refused_until[unit] = time.monotonic() + self.refusal_delay_s
                # The planner's own words, so a client (and the journal) can tell
                # "image job holds the GPU" from "model failed to load".
                raise HTTPException(503,'YakGrid did not grant this device'+(f': {why}' if why else '')
                                    +f' (request {rid})',
                                    headers={'Retry-After':'30'})
            self.refused_until.pop(unit, None)
            async with self.lock:
                if self.need_learned_at > asked:
                    # A warm finished while this grant was being answered (the one the broker
                    # dispatched for it) and taught the unit's real need: this grant was planned
                    # for less. Do not load under it again; ask for a plan for the real need,
                    # owed the whole retry window (bounded: each re-arm needs a larger need).
                    failure = failure or RuntimeError('grant_too_small')
                    deadline = max(deadline, self.need_learned_at
                                   + float(self.config.get('grant_retry_s', 300) or 0))
                elif ((not self._alive() or unit not in self.resident or granted != self.devices)
                      and self.residence_changed_at > asked):
                    # The grant is stale: while this request waited for the lock, a load
                    # or eviction here changed what holds the card, and the broker has
                    # planned that room since. Loading under it overcommits the card:
                    # zz-leaky 2026-12-21, a diarize warm evicted align at 12:39:11.78, the
                    # broker gave the room to qwen4_35b at 12:39:11.88, and align, loaded
                    # back under its earlier grant, ran out of memory mid-request. Ask again.
                    failure = failure or RuntimeError('residence_changed_since_grant')
                    log.warning('residence changed since the grant; not warming under it')
                elif not self._alive() or unit not in self.resident or granted != self.devices:
                    # The broker granted without dispatching a warm because its picture of
                    # this node said the unit was resident (it keeps a unit it stopped
                    # hearing about "resident" for `residency_grace_s`, so a worker this
                    # facade reclaimed on idle looks warm for up to 90 s; observed
                    # 2026-11-06 00:50-00:51Z). The grant stands and the planner already
                    # counts the unit's memory as taken, so load it here under that grant
                    # rather than refuse a request the fleet said yes to.
                    log.warning('admission granted but the provider is not resident; warming it under the grant')
                    try: await self._warm_locked(unit, None, decision.get('budget'),
                                                 granted, decision.get('budgets'),
                                                 decision.get('shares'))
                    except Exception as exc:
                        failure = exc
                        log.warning('warming under the grant failed: %s', type(exc).__name__)
                        if self.need_learned_at > asked:
                            deadline = max(deadline, self.need_learned_at
                                           + float(self.config.get('grant_retry_s', 300) or 0))
                if self._alive() and unit in self.resident and granted == self.devices:
                    token = uuid.uuid4().hex
                    self.holds[token] = owner or asyncio.current_task()
                    self.hold_units[token] = unit
                    self.last_used = time.monotonic()
                    break
            if time.monotonic() >= deadline:
                raise HTTPException(503,f'YakGrid grant did not warm this provider (request {rid})')
            log.warning('grant did not warm this provider; asking the broker again (%.0fs left)',
                        deadline - time.monotonic())
            await asyncio.sleep(GRANT_RETRY_POLL_S)
        if cold: self.last_warm_s = time.monotonic() - began
        return token

    def attach(self, unit=None):
        """A hold on the running worker WITHOUT asking YakGrid for room, or None when no worker
        runs. For reads of work already admitted (a managed job's status, artifacts, cancel):
        the job took its own admission, and asking again on every poll re-warmed an evicted
        unit to answer 'still running' (the pre-main drama3 facade did this; it was not landed
        until 2026-12-04)."""
        if not self._alive():
            return None
        token = uuid.uuid4().hex
        self.note_hold(token, unit=unit, explicit=True)
        return token

    async def start_without_admission(self, unit=None):
        """A hold on the worker, starting its PROCESS if needed, without asking YakGrid for room.

        For a worker that admits its own GPU work (`worker_admits: true`): xc-tower's
        perception service routes most requests to other nodes (the OCR units) and asks the
        broker itself only for what it runs locally. Admitting its default unit here for every
        request warmed an 8 GB LocateAnything model that a routed OCR request never touches,
        and when that model's snapshot was missing, all five OCR units were unreachable
        (2026-12-04)."""
        async with self.lock:
            if not self._alive():
                await self._start()
        token = uuid.uuid4().hex
        self.note_hold(token, unit=unit, explicit=True)
        return token

    async def _embedding_result(self, request, start, discard, stage):
        """Watch the connection after consuming the request body, before streaming.

        Uvicorn reports a lost socket via receive without cancelling the
        handler. A result won during cancellation still belongs to this call.
        """
        if await request.is_disconnected():
            raise HTTPException(499, f'caller left before embedding {stage}')
        task = asyncio.create_task(start())
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=0.25)
                if await request.is_disconnected():
                    raise HTTPException(499, f'caller left during embedding {stage}')
                if done:
                    return task.result()
        except BaseException:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if not task.cancelled() and task.exception() is None:
                await discard(task.result())
            raise

    async def begin_embedding(self, request, unit, **kwargs):
        # The grant belongs to the request handler through dispatch, never
        # to the short-lived acquisition task.
        owner = asyncio.current_task()

        async def release(token):
            self.finish(token, abandoned=True)

        return await self._embedding_result(
            request, lambda: self.begin(unit, owner=owner, **kwargs), release, 'admission')

    async def send_embedding(self, request, req):
        return await self._embedding_result(
            request, lambda: self.http.send(req, stream=True),
            lambda response: response.aclose(), 'dispatch')

    def _response_with_hold(self, hold, response, used=True, abandon_incomplete=False):
        if hold is not None:
            self.explicit_holds.add(hold)
        finish = self.finish

        class HeldResponse(StreamingResponse):
            async def __call__(self, scope, receive, send):
                complete = False

                async def observe(message):
                    nonlocal complete
                    await send(message)
                    if message['type'] == 'http.response.body' and not message.get('more_body', False):
                        complete = True

                try:
                    await super().__call__(scope, receive, observe)
                finally:
                    finish(hold, used, abandoned=abandon_incomplete and not complete)
                    await response.aclose()

        return HeldResponse(response.aiter_raw(), status_code=response.status_code,
            headers={k: v for k, v in response.headers.items() if k.lower() not in HOP_HEADERS})

    def embedding_response(self, hold, response):
        return self._response_with_hold(hold, response, used=True, abandon_incomplete=True)

    def http_response(self, hold, used, response):
        return self._response_with_hold(hold, response, used=used, abandon_incomplete=False)

    def finish(self, token, used=True, *, abandoned=False):
        # Synchronous on purpose: it runs in `finally` blocks that may already
        # be cancelled, where an await (it once took self.lock, which the 2 s
        # sweep holds while it polls the worker) is cancelled before it returns.
        # `used=False` (a read through `attach`) does not count as use: a poll must not keep
        # an idle unit resident.
        ask = self.asks.pop(token, None)
        held = self.holds.pop(token, None) is not None
        self._forget_hold(token)
        if held and used:
            if abandoned:
                self._log_ask(ask, 'gave_up')
                return
            self._log_ask(ask, 'served')
            now = time.monotonic()
            if ask is not None and ask['purpose'] == 'probe':
                if self.last_served is None:
                    self.last_used = now        # it started the worker: released at the floor
                return
            if self.last_session_end is not None:
                self.use_gaps.append(now - self.last_session_end)
            self.last_used = self.last_served = self.last_session_end = now

    def voices(self):
        directory = self.config.get('voices_dir')
        if not directory: return {}
        result = {}
        for p in list(Path(directory).glob('*/meta.json'))[:4096]:
            try:
                if p.stat().st_size <= 65536:
                    result[p.parent.name] = json.loads(p.read_text())
            except (OSError,ValueError): pass
        return result

    async def choose(self, path, body, content_type='', headers=None, query_params=None):
        for prefix, unit in self.config.get('routes', {}).items():
            if path.startswith(prefix):
                if unit not in self.rows: raise UnknownUnitError(unit)
                return unit
        requested = None
        if headers is not None:
            for key in ('x-yakgrid-unit', 'X-YakGrid-Unit'):
                try: value = headers.get(key)
                except AttributeError: value = None
                if value: requested = value; break
            if requested is None and hasattr(headers, 'items'):
                for key, value in headers.items():
                    if str(key).lower() == 'x-yakgrid-unit' and value:
                        requested = value; break
        if not requested and query_params is not None:
            try: requested = query_params.get('unit')
            except AttributeError: requested = None
        if requested:
            if not isinstance(requested, str) or requested not in self.rows:
                raise UnknownUnitError(requested)
            return requested
        if self.config['kind']=='polytts':
            engine = None
            media_type = content_type.partition(';')[0].strip().lower()
            if 'json' in media_type:
                try:
                    data = json.loads(body)
                    engine = data.get('engine')
                    if not engine and data.get('voice_id'):
                        engine = self.voices().get(data['voice_id'],{}).get('engine','qwen')
                except (ValueError,AttributeError):
                    raise HTTPException(400,'invalid inference JSON') from None
            elif path.rstrip('/') == '/voices' and media_type == 'multipart/form-data':
                engine = await voice_upload_engine(body, content_type)
            if engine is not None and not isinstance(engine, str):
                raise HTTPException(400,'invalid speech engine')
            if engine:
                # A request names the worker's ENGINE ("drama3"); a row is a YakGrid unit KIND
                # ("drama3_unconditioned"). xc-tower-ubuntu 2026-12-04: moved onto main, the drama3
                # facade refused every take with 400 'unknown speech engine'; the facade it
                # replaced had this rule and it was never landed. A row may name its engine;
                # a one-unit node serves whatever its worker serves, so the worker judges.
                if engine in self.rows: return engine
                named = [k for k, row in self.rows.items() if (row or {}).get('engine') == engine]
                if len(named) == 1: return named[0]
                if len(self.rows) == 1: return self.config['default_unit']
                raise HTTPException(400,'unknown speech engine')
        return self.config['default_unit']

    async def memory(self):
        if time.monotonic()-self._memory[0]<2: return self._memory[1]
        value = None
        gpu_uuid = (self.cards[self.devices[0]].get('uuid') if self.cards
                    else self.config.get('gpu_uuid'))
        if gpu_uuid:
            try:
                p = await asyncio.create_subprocess_exec('nvidia-smi','-i',gpu_uuid,
                    '--query-gpu=memory.total,memory.free','--format=csv,noheader,nounits',
                    stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
                out,_ = await asyncio.wait_for(p.communicate(),3)
                total,free = map(int,out.decode().strip().split(','))
                value = {'capacity':{'vram_bytes':total*1048576},'free':{'vram_bytes':free*1048576}}
            except Exception: pass
        if value is None and self.last_child_report.get('device_mem'):
            value = self.last_child_report['device_mem']
        self._memory = (time.monotonic(),value)
        return value

    async def residence(self):
        await self._refresh()
        # The worker's host memory, measured (resident + swapped, its whole process
        # tree), kept as the peak this node has seen. A unit that declares no
        # `ram_bytes` reports that peak, so the broker's host pool counts it:
        # xc-tower-ubuntu 2026-12-02, the FLUX worker (~24 GB of host RAM, declared
        # VRAM only) was co-placed with flash_next's 37 GB pinned arena on a 62 GB
        # host and paged 30 GB to swap, half the host's CPU in sys time.
        if self._alive():
            mem = worker_host_memory(self.process.pid, self.cgroup)
            self.host_mem_now = mem
            unit = self.warming or (next(iter(self.resident)) if len(self.resident) == 1 else None)
            if unit and mem['resident']:
                self.note_host_peak(unit, mem)
            await asyncio.get_running_loop().run_in_executor(None, self.note_measured_hold)
        if not self.resident and not self.warming:
            self._end_episode()
            self.held_now = None
        rows=[]
        # A node whose card is gone offers no unit: a broker must find nothing to place here.
        no_gpu = str(self.devices[0]).endswith('/' + NO_GPU)
        for name, original in ({} if no_gpu else self.rows).items():
            row = copy.deepcopy(original)
            figs = self.store.shapes(name, self.declared[name])
            with_host_ram(row, max((int(f.get('ram_bytes') or 0) for f in figs.values()), default=0))
            pinned = max((int(f.get('pinned_bytes') or 0) for f in figs.values()), default=0)
            if pinned:
                row['pinned_bytes'] = pinned
            if any(n > 0 for n in figs):
                # The device footprint per card layout (planner `Unit.footprint_by_cards`).
                row['footprint_by_cards'] = {str(n): {'vram_bytes': int(f['vram_bytes'])}
                                             for n, f in figs.items() if n > 0}
            held = getattr(self, 'held_now', None)
            if held and held[0] == name and name in self.resident:
                # What it holds on each card now, measured: the broker records a discrepancy
                # event when this and the footprint disagree (`reservations`).
                row['held'] = {d: int(b) for d, b in held[1].items()}

            row.update(residency=2,resident=name in self.resident,
                       loading=self.warming == name,
                       busy=bool(self._unit_protected(name)))
            if row['loading'] and self._alive():
                # What this load has taken of its `ram_bytes` so far (the broker charges the rest).
                row['host_held_bytes'] = int(self.host_mem_now['resident'])
            if (row['resident'] or row['loading']) and len(self.devices) > 1:
                row.update(devices=list(self.devices), shares=self.shares)
            rows.append(row)
        # `residence_authority: owner` -- this report comes from the process that starts
        # and stops the worker, not from a health probe against a busy server. A unit it
        # lists as not resident is NOT resident (an unreachable worker keeps its last
        # residents, `_refresh`), so a broker may stop remembering it as resident at once.
        result = dict(host_id=self.config['host_id'],node_id=self.config['node_id'],
                      residence_authority='owner',
                      # The systemd service this node runs as: what a drain's action restarts.
                      **({'service': own_service()} if own_service() else {}),
                      launch=launch_recipe(getattr(self, 'source_config', None) or self.config),
                      device_id=self.devices[0],device_candidates=self.candidates(),
                      units=rows,process_mem=self.last_child_report.get('process_mem') or
                      {'allocated_bytes':0,'reserved_bytes':0},
                      worker={'running':self._alive(),'pid':self.process.pid if self._alive() else None,
                              'last_error':self.last_error,'reclaim':'process-exit'})
        memory = await self.memory()
        if memory: result['device_mem']=memory
        host = system_host_memory()
        if host: result['host_mem']=host
        if self.cards is not None:
            result['candidate_mem'] = await self.candidate_memory()
        return result

    def candidates(self):
        """Every card this node can start its worker on, the running primary first."""
        if self.cards is None:
            return [self.config.get('device_id')]
        return [self.devices[0]] + [d for d in self.cards if d != self.devices[0]]

    async def candidate_memory(self):
        """Each candidate card's measured memory (nvidia-smi), cached 2 s."""
        cached = getattr(self, '_cards_mem', (0, {}))
        if time.monotonic() - cached[0] < 2:
            return cached[1]
        value = {}
        if self.config.get('device_candidates') == 'auto':
            try:
                inventory = await asyncio.get_running_loop().run_in_executor(
                    None, gpu_inventory, machine_name())
                value = {c['id']: {'capacity': c['capacity'], 'free': c['free']}
                         for c in inventory if c['id'] in self.cards}
            except Exception:
                value = {}
        self._cards_mem = (time.monotonic(), value)
        return value

    def cold_start_s(self):
        """Per unit, the median wait of its recent cold starts and how many were seen."""
        return {unit: {'value': round(statistics.median(waits), 2), 'sample_count': len(waits)}
                for unit, waits in self.cold_waits.items() if waits}

    async def capability(self):
        report=await self.residence()
        busy=await self.device_busy()
        hold=self.hold()
        return dict(kind=self.config['kind'],host_id=self.config['host_id'],node_id=self.config['node_id'],
                    device_id=self.devices[0],device_candidates=self.candidates(),
                    region=self.config.get('region'),units=[r['kind'] for r in report['units']],resident=sorted(self.resident),
                    identity={'state':'present'},
                    ready=not hold and not busy,
                    detail=hold or busy or 'YakGrid process-managed provider',
                    # Explicit, so a ranker never has to parse `detail`: a node
                    # whose device an exclusive lease holds cannot LOAD either,
                    # so it is not a "cold" candidate.
                    **({'device_busy':busy} if busy else {}),
                    inventory={'voice':sorted(self.voices())} if self.config['kind']=='polytts' else self.config.get('inventory',{}),
                    # The device's measured memory (`device_mem` in the fleet view): a
                    # ranker can see that a cold unit cannot fit there now instead of
                    # learning it from a refused session.
                    load={'in_flight':self.active,'in_flight_source':'server',
                          'resident_units':len(self.resident),
                          **({'cold_start_s':cold} if (cold:=self.cold_start_s()) else {}),
                          **({'device':report['device_mem']} if report.get('device_mem') else {})},
                    worker=report['worker'])

    async def close(self):
        if self._closed:return
        self._closed=True
        async with self.lock: await self._stop('shutdown')
        await self.http.aclose()


def create_app(node):
    async def maintain():
        card_check=time.monotonic()+30
        while True:
            await asyncio.sleep(2)
            if node.card_unreadable and time.monotonic()>=card_check:
                try: await asyncio.get_running_loop().run_in_executor(None,node.recheck_card)
                except Exception as error: node.last_error=type(error).__name__
                card_check=time.monotonic()+30
            try: await node.sweep()
            except Exception as error: node.last_error=type(error).__name__

    async def announce():
        config=node.config
        body={'facade_url':config.get('announce_url',f"http://127.0.0.1:{config['port']}/livestack"),
              'host_id':config['host_id'],'kinds':[config['kind']]}
        if config.get('region'):body['region']=config['region']
        targets=[body['facade_url']]
        if config.get('mesh_url'):targets.append(config['mesh_url'])
        while True:
            for broker in config.get('announce_brokers',[config.get('broker_url','http://127.0.0.1:8799')]):
                for target in targets:
                    try: await node.http.post(broker.rstrip('/')+'/peers',json={**body,'facade_url':target},timeout=5)
                    except httpx.HTTPError: pass
            await asyncio.sleep(15)

    @asynccontextmanager
    async def lifespan(app):
        mesh=None
        if node.config.get('framework_root'):
            sys.path.insert(0,node.config['framework_root'])
            from livestack_node import mesh_attach,relay_control
            target=mesh_attach.resolve_mesh_target()
            if target:
                node.config['mesh_url']=target.advertised_url_for('/livestack')
                mesh=mesh_attach.start_mesh_attach(
                    f"http://127.0.0.1:{node.config['port']}",
                    relay_config=relay_control.RelayConfig.from_env(),daemon_id=target.daemon_id,
                    state=mesh_attach.MeshAttachState())
        tasks=[asyncio.create_task(maintain()),asyncio.create_task(announce())]
        try: yield
        finally:
            for task in tasks:task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
            await node.close()
            if mesh:mesh.stop()

    app=FastAPI(lifespan=lifespan)

    @app.get('/livestack/residence')
    async def residence():return await node.residence()

    @app.get('/livestack/capability')
    async def capability():return await node.capability()

    @app.get('/health')
    async def health():
        c=await node.capability()
        body={'status':'ok' if not node.last_error else 'degraded','managed':True,
              'manager':{'resident':c['resident'],'idle_seconds':node.config.get('idle_seconds',60)},
              'worker':c['worker'],'request_log':node.demand.status()}
        if not c['ready'] and not node.hold():
            # Not 200: a prober that reads /health must not rank a node that
            # would refuse every session ahead of one that would serve it.
            from fastapi.responses import JSONResponse
            return JSONResponse({**body,'status':'device_busy','detail':c['detail'],'degraded':bool(node.last_error)},status_code=503)
        return body

    @app.get('/voices')
    async def voices():return {'voices':sorted(node.voices())}

    @app.get('/v1/models')
    async def models():
        return {'object':'list','data':[{'id':r.get('attributes',{}).get('model',n),'object':'model'}
                                      for n,r in node.rows.items()]}

    def control(request):
        # Preserve a deployment's existing authenticated node control contract.
        token_file=node.config.get('control_token_file')
        if token_file:
            import hmac
            expected='Bearer '+Path(token_file).read_text().strip()
            if not hmac.compare_digest(request.headers.get('authorization',''),expected):
                raise HTTPException(401,'YakGrid node control credential required')
        elif os.environ.get('LIVESTACK_NODE_TOKENS_FILE') or os.environ.get('LIVESTACK_NODE_TOKENS'):
            from livestack_node.fleet_auth import principals_from_env,bearer_token,principal_for
            principals=principals_from_env(file_var='LIVESTACK_NODE_TOKENS_FILE',inline_var='LIVESTACK_NODE_TOKENS')
            try:principal_for(principals,bearer_token(request.headers.get('authorization')))
            except Exception:raise HTTPException(401,'YakGrid node control credential required') from None
        return {'Authorization':request.headers['authorization']} if request.headers.get('authorization') else {}

    @app.post('/livestack/model/warm')
    async def warm(request:Request):
        headers=control(request);data=await request.json()
        device=data.get('device',data.get('device_id',node.devices[0]))
        devices=data.get('devices') or [device]
        if devices[0] != device or not node.owns(tuple(devices)):
            raise HTTPException(409,'wrong provider device')
        return await node.warm(data.get('unit'),headers,data.get('budget'),
                               devices,data.get('budgets'),data.get('shares'))

    @app.post('/livestack/model/evict')
    async def evict(request:Request):
        headers=control(request);data=await request.json()
        return await node.evict(data.get('unit'),headers)

    @app.post('/livestack/model/reclaim')
    async def reclaim(request:Request):
        control(request)
        async with node.lock:
            await node._refresh()
            if not node._protected() and not node.resident:await node._stop('reclaimed')
        return {'reclaimed':not node._alive()}

    @app.post('/livestack/lease')
    async def lease(request:Request):
        control(request);data=await request.json();unit=data.get('kind',node.config['default_unit'])
        hold=await node.begin(unit)
        try:
            ident=uuid.uuid4().hex;ttl=max(1,min(float(data.get('ttl_seconds') or 60),300))
            node.leases[ident]={'unit':unit,'deadline':time.monotonic()+ttl}
            return {'lease_id':ident,'kind':unit,'expires_at':time.monotonic()+ttl}
        finally:node.finish(hold)

    @app.post('/livestack/lease/{ident}/{operation}')
    async def lease_update(ident:str,operation:str,request:Request):
        control(request)
        if operation=='release':return {'released':node.leases.pop(ident,None) is not None}
        if operation!='heartbeat' or ident not in node.leases:raise HTTPException(404,'lease not found')
        data=await request.json();ttl=max(1,min(float(data.get('ttl_seconds') or 60),300))
        node.leases[ident]['deadline']=time.monotonic()+ttl
        return {'lease_id':ident,'expires_at':node.leases[ident]['deadline']}

    def device_leases(request):
        # `X-YakGrid-Device-Lease`: the ordered exclusive-device lease ids an ingress holds
        # for this request. Honoured only where the deployment names their owner.
        raw=request.headers.get('x-yakgrid-device-lease')
        if not raw or not node.config.get('device_lease_owner'):return None
        try:ids=json.loads(raw)
        except ValueError:raise HTTPException(400,'malformed device lease header') from None
        if (not isinstance(ids,list) or not ids or len(set(ids))!=len(ids)
                or any(not isinstance(v,str) or not v for v in ids)):
            raise HTTPException(400,'malformed device lease header')
        return ids

    def purpose(headers,start=None):
        # `X-YakGrid-Purpose: probe`, or `purpose` in a speech session's `start` frame (it
        # survives the relays between a phone and here). Anything else is a real request: an
        # unknown word must not make a person's request invisible.
        said=(headers or {}).get('x-yakgrid-purpose') or (start or {}).get('purpose')
        return 'probe' if said=='probe' else 'real'

    def origin(headers):
        # For the request log only: the id that joins it to the router's and broker's records,
        # and the region the request entered from. Anything but a short token is dropped.
        def token(name):
            value=(headers or {}).get(name) or ''
            return value if re.fullmatch(r'[A-Za-z0-9._:-]{1,128}',value) else None
        return {'request_id':token('x-request-id'),'client_region':token('x-yakgrid-client-region')}

    def header_patience(headers):
        raw=(headers or {}).get('x-yakgrid-wait-s')
        if raw is None:
            return None
        # A typo is the caller's to fix, not a silent "wait 0" and an unexplained refusal
        # (the pre-main drama3 facade, d446ef9c, answered 400 here).
        try:value=float(raw)
        except (ValueError,TypeError):raise HTTPException(400,'malformed X-YakGrid-Wait-S header') from None
        return max(0.0,min(value,3600))

    def patience(body,content_type,headers=None):
        # `yakgrid_wait_s` in a JSON request body, or the `X-YakGrid-Wait-S` header (any
        # method: a GET carries no body): how long the caller can wait for the device
        # (0..3600 s). `None` when the caller specified neither, so `begin` applies the
        # node's `admit_wait_s`; explicit `0` is kept as `0` (ask immediately).
        value=header_patience(headers)
        if 'json' in content_type:
            try:raw=json.loads(body).get('yakgrid_wait_s')
            except (ValueError,TypeError,AttributeError):raw=None
            if raw is not None:
                try:v=float(raw)
                except (ValueError,TypeError):v=None
                if v is not None:
                    value=max(value or 0.0,v)
        return None if value is None else max(0.0,min(value,3600))

    caller_token_file=node.config.get('caller_token_file')

    def caller_allowed(request):
        """When the worker behind this node requires a bearer credential, the node checks it
        before asking YakGrid for room (`caller_token_file`, the worker's own token file):
        2026-12-03, a FLUX depth request without one was admitted, loaded the 40 GB unit for
        five minutes, and only then got the worker's 401."""
        if not caller_token_file:
            return True
        try:
            token=Path(caller_token_file).read_text().strip()
        except OSError:
            return True        # unreadable here: the worker still decides
        import secrets
        return secrets.compare_digest(request.headers.get('authorization',''),f'Bearer {token}')

    @app.api_route('/{path:path}',methods=['GET','POST','PUT','DELETE','PATCH'])
    async def proxy(path:str,request:Request):
        if path.startswith('livestack/'):raise HTTPException(404,'unknown YakGrid control route')
        if request.method!='GET' and not caller_allowed(request):
            raise HTTPException(401,'credential required (checked before admission)')
        maximum=node.config.get('max_request_bytes',128*1024*1024)
        body=bytearray()
        async for chunk in request.stream():
            if len(body)+len(chunk)>maximum:raise HTTPException(413,'inference body exceeds limit')
            body.extend(chunk)
        try:
            unit=await node.choose('/'+path,body,request.headers.get('content-type',''),
                                   headers=request.headers,query_params=request.query_params)
        except UnknownUnitError as exc:
            return JSONResponse({'error':'unknown_unit','unit':exc.unit},status_code=400)
        # A read of a managed job (its status, artifacts, cancel) rides the running worker:
        # the job holds its own admission. Anything else, or no worker, is admitted.
        # So does any GET/HEAD while the worker runs (a capabilities or voices read): it needs
        # no room, and admitting it fenced it during a drain and kept an idle unit resident.
        # Both rules are the pre-main drama3 facade's (d446ef9c), lost on the move to main.
        read_only=request.method in ('GET','HEAD') or (
            request.method=='POST' and '/jobs/' in '/'+path and path.rstrip('/').endswith('/cancel'))
        hold=node.attach(unit) if read_only else None
        used=hold is None
        embedding = request.method == 'POST' and path.rstrip('/') == 'v1/embeddings'
        if used and node.config.get('worker_admits'):
            # The worker asks the broker for what it runs here; the facade only keeps it running.
            hold=await node.start_without_admission(unit)
        elif used:
            options = dict(wait_s=patience(body, request.headers.get('content-type',''), request.headers),
                           device_lease_ids=device_leases(request), purpose=purpose(request.headers),
                           **origin(request.headers))
            if embedding:
                hold = await node.begin_embedding(request, unit, **options)
            else:
                hold = await node.begin(unit, **options)
        sending=None
        try:
            headers={k:v for k,v in request.headers.items() if k.lower() not in HOP_HEADERS}
            req=node.http.build_request(request.method,node.worker_url+'/'+path,
                params=request.query_params,headers=headers,content=bytes(body))
            # Until the worker answers, a caller that hangs up cuts the call to the
            # worker too, so the worker sees its client go and stops its GPU work.
            # The facade used to wait on regardless: on node-a, 2026-11-07, a
            # FLUX.2 job ran 12-15 min for a gateway that had already left.
            if embedding:
                response = await node.send_embedding(request, req)
                return node.embedding_response(hold, response)
            else:
                sending=asyncio.ensure_future(node.http.send(req,stream=True))
                while not (await asyncio.wait({sending},timeout=1.0))[0]:
                    if await request.is_disconnected():
                        sending.cancel()
                        await asyncio.gather(sending,return_exceptions=True)
                        raise HTTPException(503,'caller went away; worker call cut')
                response=sending.result()
        except httpx.TimeoutException as e:
            # Named, so a caller can tell a slow worker from a crashed facade: unnamed it was a
            # bare 500 (xc-tower 2026-12-02 12:33; the c1761ed3-proxy-timeout facade named it).
            node.finish(hold,used)
            raise HTTPException(504,f'worker did not answer within proxy_timeout_s ({type(e).__name__})') from None
        except BaseException as exc:
            if sending is not None:sending.cancel()
            abandoned = embedding and (isinstance(exc, asyncio.CancelledError)
                                       or isinstance(exc, HTTPException) and exc.status_code == 499)
            node.finish(hold, used, abandoned=abandoned)
            raise
        return node.http_response(hold, used, response)

    @app.websocket('/{path:path}')
    async def websocket(path:str,ws:WebSocket):
        import websockets
        await ws.accept()
        start=None
        first=None
        session=None
        admission=None
        start_id=None
        hold=None
        owner=asyncio.current_task()
        send_lock=asyncio.Lock()
        pending=None
        header_unit=ws.headers.get('x-yakgrid-unit')
        query_unit=dict(parse_qsl(ws.url.query,keep_blank_values=True)).get('unit')
        unit=header_unit or query_unit or node.config['default_unit']

        async def send_json(payload):
            async with send_lock:await ws.send_json(payload)

        async def reject_unit(payload):
            try:
                async with send_lock:await ws.send_json(payload)
            except Exception:pass
            try:await ws.close(code=1008)
            except Exception:pass

        async def refuse(reason):
            # The client is told WHY, in an error frame and in the close reason
            # (a close reason is bounded to 123 bytes), instead of a bare 1013.
            log.warning('speech session refused: %s',reason)
            try:
                async with send_lock:
                    await ws.send_json({'type':'error','error':reason})
                    await ws.close(code=1013,reason=reason[:100])
            except RuntimeError:pass

        async def admit_and_report(selected_unit):
            """Admit on its own task so the socket keeps answering while a cold
            worker loads, and tell the client how long it has been and how long
            it is expected to take. A failure closes the socket with its reason."""
            nonlocal hold
            began=time.monotonic()
            try:ws_wait=header_patience(ws.headers)
            except HTTPException as exc:
                await refuse(str(exc.detail))
                return
            task=asyncio.create_task(node.begin(selected_unit,owner,wait_s=ws_wait,purpose=purpose(
                ws.headers,(session or {}).get('start')),**origin(ws.headers)))
            grace=node.config.get('warm_notice_after_s',.25)
            expected=node.config.get('warm_expected_s',node.last_warm_s)
            async def abandon():
                # Cancelled, or the socket closed under a warming note: a grant
                # that lands anyway must not keep its hold.
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
                if not task.cancelled() and task.exception() is None:node.finish(task.result())
            try:
                while True:
                    done,_=await asyncio.wait({task},timeout=1 if time.monotonic()-began>=grace else grace)
                    if done:break
                    note={'type':'warming','elapsedMs':int((time.monotonic()-began)*1000)}
                    if expected:note['expectedMs']=int(expected*1000)
                    if start_id:note['sessionId']=start_id
                    try:await send_json(note)
                    except RuntimeError:await abandon();return
            except BaseException:
                await abandon();raise
            try:hold=task.result()
            except HTTPException as exc:await refuse(str(exc.detail))
            except Exception as exc:await refuse('YakGrid admission failed: '+type(exc).__name__)
            else:
                if hold:node.note_hold(hold,unit=selected_unit,owner=owner,explicit=True)

        async def release():
            nonlocal hold
            if hold:
                node.finish(hold)
                hold=None

        try:
            # Admission starts at `start`/`resume` (the app opens the socket when
            # the person taps the mic), so the load overlaps with them speaking.
            # `admit_on: "first_audio"` restores allocate-on-first-byte for a
            # client that opens its socket long before it records.
            while first is None:
                message=await ws.receive()
                if message['type']=='websocket.disconnect':return
                if message.get('text'):
                    try:data=json.loads(message['text'])
                    except ValueError:data={}
                    if data.get('type') in ('start','resume'):
                        if data.get('protocol')!=1 or not data.get('sessionId'):
                            await ws.send_json({'type':'error','error':'invalid ASR session setup'});continue
                        explicit=data.get('unit')
                        if explicit in (None,''):explicit=None
                        requested=explicit or header_unit or query_unit
                        start_id=data['sessionId']
                        if requested and (not isinstance(requested,str) or requested not in node.rows):
                            await reject_unit({'type':'error','error':'bad_request','reason':'unknown_unit',
                                              'unit':requested,'sessionId':start_id})
                            return
                        session=node.session(data['sessionId'],data['type']=='resume')
                        original_unit=session.get('unit')
                        if data['type']=='resume' and original_unit:
                            if requested and requested!=original_unit:
                                await reject_unit({'type':'error','error':'bad_request','reason':'unit_mismatch',
                                                  'unit':requested,'sessionId':start_id})
                                return
                            unit=original_unit
                        else:
                            unit=requested or node.config['default_unit']
                        session['unit']=unit
                        start=message['text']
                        if data['type']=='start':session['start']={**data,'unit':unit}
                        elif session['start'] is None:
                            session['start']={**data,'type':'start','unit':unit}
                        elif 'context' in data and data['context']!=session['start'].get('context'):
                            await ws.send_json({'type':'error','error':'resume context does not match the original session'});return
                        else:session['start']={**session['start'],'unit':unit}
                        ack={'type':'resumed' if data['type']=='resume' else 'started',
                             'protocol':1,'sessionId':data['sessionId'],'ackSeq':-1}
                        if int(data.get('control') or 1)>=2:ack['control']=2
                        await send_json(ack)
                        if admission is None and node.config.get('admit_on','start')=='start':
                            admission=asyncio.create_task(admit_and_report(unit))
                        continue
                if unit not in node.rows:
                    await reject_unit({'type':'error','error':'bad_request','reason':'unknown_unit',
                                      'unit':unit})
                    return
                first=message
            if admission is None:
                admission=asyncio.create_task(admit_and_report(unit))
            # While admission (and a cold worker's load) runs, the door KEEPS
            # READING. `started` above told the client to stream; a door that then
            # stops reading accepts a session it does not serve -- the client fills
            # its unacked window (25 chunks, ~2 s), stalls, and gives up with most
            # of the utterance never sent (2026-11-17 14:05 CST, via hto-histo-na:
            # 25 of 134 chunks left the phone, node-d attached 12 s later).
            # Audio frames go into the session's bounded resume cache and are
            # acked through the highest contiguous seq; anything else is held and
            # forwarded in order once the worker is attached.
            held=[]
            acked=-1

            async def take(message):
                nonlocal acked
                frame=message.get('bytes')
                if (session is not None and frame is not None and frame[:4]==b'BASR'
                        and len(frame)>=16):
                    node.cache_frame(session,frame)
                    while acked+1 in session['frames']:acked+=1
                    if acked>=0:
                        await send_json({'type':'ack','protocol':1,'sessionId':start_id,'ackSeq':acked})
                    return
                if len(held)>=256:raise RuntimeError('ASR held control capacity exceeded')
                held.append(message)

            await take(first)
            while not admission.done():
                if pending is None:pending=asyncio.create_task(ws.receive())
                done,_=await asyncio.wait({admission,pending},return_when=asyncio.FIRST_COMPLETED)
                if pending in done:
                    message=pending.result();pending=None
                    if message['type']=='websocket.disconnect':
                        admission.cancel()
                        try:await admission
                        except asyncio.CancelledError:
                            # Ours, from the cancel above; re-raise only if this
                            # handler itself is being cancelled.
                            if asyncio.current_task().cancelling():raise
                        except Exception:pass
                        await release()
                        return
                    await take(message)
            await admission
            if not hold:return
            try:
                backend_url=node.worker_url.replace('http://','ws://')+'/'+path
                query_pairs=[(k,v) for k,v in parse_qsl(ws.url.query,keep_blank_values=True) if k!='unit']
                query_pairs.append(('unit',unit))
                backend_url+='?'+urlencode(query_pairs)
                ws_params=inspect.signature(websockets.connect).parameters
                header_kw=('additional_headers' if 'additional_headers' in ws_params
                           else 'extra_headers' if 'extra_headers' in ws_params else None)
                connect_kw={'max_size':node.config.get('max_request_bytes',128*1024*1024)}
                if header_kw:connect_kw[header_kw]={'X-YakGrid-Unit':unit}
                async with websockets.connect(backend_url,**connect_kw) as backend:
                    if start:
                        if session is not None and session['worker_pid']!=node.process.pid and session.get('start') is not None:
                            forward={**session['start'],'type':'start','unit':unit}
                        else:
                            parsed=json.loads(start)
                            forward={**(parsed if isinstance(parsed,dict) else {}),'unit':unit}
                        start=json.dumps(forward)
                        await backend.send(start)
                        setup_timeout=max(0.05,float(node.config.get('backend_setup_timeout_s',15)))
                        setup_deadline=time.monotonic()+setup_timeout
                        setup_task=asyncio.create_task(backend.recv())
                        try:
                            while True:
                                if pending is None:pending=asyncio.create_task(ws.receive())
                                remaining=max(0.0,setup_deadline-time.monotonic())
                                done,_=await asyncio.wait({setup_task,pending},
                                    return_when=asyncio.FIRST_COMPLETED,timeout=remaining)
                                if setup_task in done:
                                    setup=setup_task.result()
                                    break
                                if not done:
                                    raise TimeoutError('worker setup timeout')
                                client_message=pending.result();pending=None
                                if client_message['type']=='websocket.disconnect':return
                                await take(client_message)
                        finally:
                            if not setup_task.done():
                                setup_task.cancel()
                                await asyncio.gather(setup_task,return_exceptions=True)
                        try:setup_data=json.loads(setup)
                        except (ValueError,TypeError):setup_data={}
                        if setup_data.get('type') not in ('started','resumed'):
                            await ws.send_text(setup);return
                        if session is not None:session['worker_pid']=node.process.pid
                    async def send(message):
                        if message.get('bytes') is not None:
                            if session is not None:node.cache_frame(session,message['bytes'])
                            await backend.send(message['bytes'])
                        elif message.get('text') is not None:await backend.send(message['text'])
                    async def upstream():
                        nonlocal pending
                        while True:
                            if pending is not None:
                                message=await pending;pending=None
                            else:message=await ws.receive()
                            if message['type']=='websocket.disconnect':return
                            await send(message)
                    async def downstream():
                        # A worker that returns after its `final` without a close
                        # frame (polyasr did, 2026-12-15) ends the socket abnormally.
                        # Once the final has gone to the client that is the end of a
                        # served session, not a refusal: the router logged every
                        # successful dictation as 503 "YakGrid inference unavailable:
                        # ConnectionClosedError".
                        ended=False
                        try:
                            async for message in backend:
                                if isinstance(message,bytes):await ws.send_bytes(message)
                                else:
                                    try:control_message=json.loads(message)
                                    except ValueError:control_message={}
                                    if not isinstance(control_message,dict):control_message={}
                                    if control_message.get('type') in ('final','done'):ended=True
                                    if session is not None:
                                        if control_message.get('type')=='final':
                                            session['final']=control_message
                                        elif control_message.get('type')=='done':session['done']=control_message
                                        session['used']=time.monotonic()
                                    await ws.send_text(message)
                        except websockets.ConnectionClosed:
                            if not ended:raise
                    tasks=[asyncio.create_task(downstream())]
                    try:
                        if session is not None:
                            for seq,frame in sorted(tuple(session['frames'].items())):await backend.send(frame)
                        # `first` and every frame read during admission are in the
                        # replay above; the held control messages follow in order.
                        for message in held:await send(message)
                        tasks.append(asyncio.create_task(upstream()))
                        done,_=await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
                        for task in done:task.result()
                    finally:
                        for task in tasks:task.cancel()
                        await asyncio.gather(*tasks,return_exceptions=True)
                # A served session closes with 1000. Returning without a close
                # frame drops the connection, which the next hop reads as an
                # abnormal close (the same fault as the worker's, above).
                try:
                    async with send_lock:await ws.close(code=1000)
                except RuntimeError:pass   # the client already closed
            finally:await release()
        except WebSocketDisconnect:pass
        except RuntimeError as exc:
            await refuse('YakGrid speech session unavailable: '+str(exc)[:60])
        except Exception as exc:
            await refuse('YakGrid inference unavailable: '+type(exc).__name__)
        finally:
            if admission is not None and not admission.done():
                admission.cancel()
                await asyncio.gather(admission,return_exceptions=True)
            if pending is not None:
                if not pending.done():pending.cancel()
                await asyncio.gather(pending,return_exceptions=True)
                pending=None
            await release()

    return app


def main():
    import uvicorn
    config_path=Path(sys.argv[1])
    if config_path.stat().st_size>1024*1024:raise ValueError('process_node_configuration_bound')
    config=json.loads(config_path.read_text())
    source_config=copy.deepcopy(config)     # the file as written: what launch_recipe reports
    # A serving facade must never inherit a CUDA package path from its worker.
    if 'torch' in sys.modules or 'mlx.core' in sys.modules:
        raise RuntimeError('process_node_cpu_interpreter_required')
    config=probe_units(config)
    if config.get('listen_ports'):
        import socket
        sockets=[]
        for port in config['listen_ports']:
            listener=socket.socket()
            listener.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
            listener.bind((config.get('listen_host','0.0.0.0'),port))
            listener.listen(256);sockets.append(listener)
        node=ProcessNode(config); node.source_config=source_config
        uvicorn.Server(uvicorn.Config(create_app(node),log_level='warning')).run(sockets=sockets)
    else:
        node=ProcessNode(config); node.source_config=source_config
        uvicorn.run(create_app(node),host=config.get('listen_host','0.0.0.0'),port=config['port'],log_level='warning')


if __name__=='__main__':main()
