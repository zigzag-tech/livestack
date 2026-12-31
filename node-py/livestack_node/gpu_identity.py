"""Which NVIDIA cards this host has, and whether a configured card is one of them.

A device id is `<machine>/<sha256(uuid)[:8]>`, so it names one physical card. Configurations
name cards too (`LIVESTACK_DEVICE_ID`, `LIVESTACK_NVML_GPU_UUID`, `LIVESTACK_DEVICE_METERS`, a
process node's `device_id`/`gpu_uuid`), and they outlive the card: when zz-dragon's card was
replaced and zz-leaky's removed (2026-12-30), every service kept advertising the old one, and a
broker that could not measure it assumed its configured size.

Three answers, never two: the cards ("ok"), "none", and "unreadable". A failing card must not
read as an absent one, so "none" needs the PCI bus to agree; anything else that is not a clean
list is "unreadable", and GPU admission is refused until it reads.

Stdlib only. The process-node facade ships as one file and carries its own copy of the functions
between the two marks (tests/test_gpu_identity.py compares them).
"""
from __future__ import annotations

import hashlib
import os
import re
import socket
import subprocess
import sys
import threading

# --- shared with process_node.py: keep both copies identical ---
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


def _hex_id(device_id):
    return bool(re.fullmatch('[0-9a-f]{8}', str(device_id).rpartition('/')[2]))


class LocalGpus:
    """The host broker's view of its own machine's cards: a device id that names a card of this
    machine is planned on only while that card is present. It covers every node that reports
    here, so a node on an older release cannot put a removed card back in the plan.

    Read once at start; while the driver is unreadable it is read again every `retry_s` (hostd's
    thread), so a driver that was only slow at boot needs no restart. A good reading is kept: one
    slow nvidia-smi under load must not take live cards away."""

    def __init__(self, machines, log=print):
        self.machines, self.log = set(machines), log
        self.state, self.cards, self.detail = read_cards()
        self._told = set()

    def recheck(self):
        if self.state != 'unreadable':
            return
        self.state, self.cards, self.detail = read_cards()
        if self.state != 'unreadable':
            self.log(f'[yakgrid] NVIDIA driver reads again: {self.view()}')

    def watch(self, retry_s=30.0):
        def loop():
            stop = threading.Event()
            while self.state == 'unreadable':
                stop.wait(retry_s)
                self.recheck()
        if self.state == 'unreadable':
            threading.Thread(target=loop, name='gpu-identity', daemon=True).start()

    def refuses(self, device_id):
        """Why nothing may be planned on this device, or None."""
        if not _hex_id(device_id) or device_id.rpartition('/')[0] not in self.machines:
            return None
        if device_id.rpartition('/')[2] in self.cards:
            return None
        why = (f'NVIDIA driver cannot be read ({self.detail})' if self.state == 'unreadable'
               else f"card is not in this host (found {', '.join(self.cards.values()) or 'no card'})")
        if (device_id, self.state) not in self._told:
            self._told.add((device_id, self.state))
            self.log(f'[yakgrid] device {device_id} refused: {why}')
        return why

    def view(self):
        return {'state': self.state, 'cards': dict(self.cards),
                'detail': None if self.state == 'ok' else self.detail}

    def meters(self, configured):
        """`LIVESTACK_DEVICE_METERS` (device id -> CUDA index) for the cards present. Unchanged
        while every named card is here, or while the driver cannot say. Otherwise an index may
        point at another card, so each remaining card is metered by its uuid instead; on a
        one-card host that is the card found."""
        cards = [d for d in configured if _hex_id(d)]
        gone = [d for d in cards if d.rpartition('/')[2] not in self.cards]
        if not gone or self.state == 'unreadable':
            return configured
        out = {d: i for d, i in configured.items() if d not in cards}
        out.update({d: self.cards[d.rpartition('/')[2]] for d in cards if d not in gone})
        if len(self.cards) == 1:
            [(suffix, card)] = self.cards.items()
            out[f"{gone[0].rpartition('/')[0]}/{suffix}"] = card
        self.log(f"[yakgrid] LIVESTACK_DEVICE_METERS names {', '.join(gone)}, not in this host; found "
                 f"{', '.join(self.cards.values()) or 'no card'}; metering {sorted(out) or 'nothing'}")
        return out


_said = set()


def settle_env(machines, log=print):
    """Bring this process's environment to the card it is really on, and return its device id.

    Every variable that held the replaced id or uuid is rewritten (`LIVESTACK_DEVICE_ID`,
    `LIVESTACK_NVML_GPU_UUID`, `CUDA_VISIBLE_DEVICES`, ...), so meters and child engines agree."""
    old_id = (os.environ.get('LIVESTACK_DEVICE_ID') or '').strip()
    old_uuid = (os.environ.get('LIVESTACK_NVML_GPU_UUID') or '').strip() or None
    device_id, card, _, note = settle_card(old_id, old_uuid, machines)
    if note and note not in _said:
        _said.add(note)
        log(f'[livestack] {note}')
    if card and device_id:
        renamed = {old_id: device_id, old_uuid: card}
        for key, value in list(os.environ.items()):
            if value and renamed.get(value.strip(), value) != value:
                os.environ[key] = renamed[value.strip()]
    return device_id


def machine_names(*extra):
    host = socket.gethostname()
    return [n for n in ((os.environ.get('LIVESTACK_MACHINE_ID') or '').strip(),
                        host.split('.')[0], host, *extra) if n]
