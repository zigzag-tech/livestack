import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from livestack_node.workloads import provision_workspace as pw


class TestProvisionWorkspace(unittest.TestCase):
    def test_existing_mount_ownership(self):
        """Reprovisioning must respect both TaskEnvironmentStore and the private workspace."""
        account = SimpleNamespace(pw_uid=1001, pw_gid=1002)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image, marker, mount = root/'image', root/'marker', root/'mount'
            image.write_bytes(b'x')
            marker.write_text('{}')
            mount.mkdir()
            commands = {'blkid': 'ext4', 'systemd-escape': 'test.mount', 'findmnt': '/dev/loop0',
                        'losetup': str(image), 'systemctl': '', 'tune2fs': 'Filesystem features: project quota'}
            real_stat = Path.stat

            def stat_mount(path, **kwargs):
                if path == mount:
                    return SimpleNamespace(st_dev=-1, st_mode=stat.S_IFDIR | 0o755)
                return real_stat(path, **kwargs)

            with patch.object(pw, 'Path', lambda name: root if name == '/etc/systemd/system' else Path(name)), \
                    patch.object(pw, 'run', lambda *args: commands[args[0]]), \
                    patch.object(Path, 'is_mount', lambda p: p == mount), \
                    patch.object(Path, 'stat', stat_mount), patch.object(os, 'chown') as chown:
                for retained, uid, mode in [(False, 1001, 0o700), (True, 0, 0o1770)]:
                    with self.subTest(retained=retained):
                        (root/'test.mount').unlink(missing_ok=True)
                        pw._allocate_image(root, image, mount, marker, {}, 1, account, retained=retained)
                        chown.assert_called_with(mount, uid, account.pw_gid)
                        self.assertEqual(stat.S_IMODE(real_stat(mount).st_mode), mode)

    def test_restricted_umask_preserves_worker_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()/'livestack-workloads'

            def root_stat(path):
                return SimpleNamespace(st_uid=0, st_mode=os.lstat(path).st_mode)

            mask = os.umask(0o077)
            try:
                with patch.object(pw, 'Path', return_value=base), patch.object(Path, 'lstat', root_stat):
                    worker = pw._provision_root('worker')
                    env = pw._provision_root('environment-hosts', 'host')
                    for root in (base, worker, env.parent, env):
                        self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o711, root)
                    worker.chmod(0o700)
                    pw._provision_root('worker')
                    self.assertEqual(stat.S_IMODE(worker.stat().st_mode), 0o711)
                    (base/'alias').symlink_to(worker)
                    with self.assertRaisesRegex(ValueError, 'root-owned'):
                        pw._provision_root('alias')
            finally:
                os.umask(mask)
