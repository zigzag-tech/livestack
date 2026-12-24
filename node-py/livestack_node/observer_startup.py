"""One bounded publication window for a restarting fleet observer."""

from time import monotonic
import os
import re


class StartupInventory:
    """Only measured units can cover a declared class. No targets are retained."""

    def __init__(self, *, observer: bool):
        key = 'LIVESTACK_FLEET_STARTUP_CLASSES'
        raw = os.environ.get(key, '') if observer else ''
        names = [s.strip() for s in raw.split(',', 8)] if raw else []
        if len(raw) > 520 or len(names) > 8 or any(
                not re.fullmatch(r'[a-z][a-z0-9_.-]{0,63}', name) for name in names):
            raise ValueError(f'{key} expects up to eight comma-separated service classes')
        self.required = frozenset(names)
        self.deadline = monotonic() + 30.0  # one normal registration interval
        self.pending = bool(names)

    def inspect(self, view: dict) -> list:
        # Called only for reads which started while pending. Even if a newer
        # read has since opened the gate, check this response on its own.
        observed = set()
        for host in view['hosts'].values():
            for node in host['nodes']:
                if node.get('state') != 'fresh' or node.get('ready') is not True:
                    continue
                for unit in node.get('units', ()):
                    kind = (unit.get('attributes') or {}).get('class')
                    if isinstance(kind, str) and kind in self.required:
                        observed.add(kind)
        missing = sorted(self.required - observed)
        if not missing:
            self.pending = False
            return []
        if monotonic() < self.deadline:
            return missing
        # A service may really be gone. Keep reporting the measured absence
        # after the grace period, with a diagnostic until startup completes.
        view.setdefault('degraded', []).append('fleet_registration_incomplete')
        view['missing_startup_classes'] = missing
        return []
