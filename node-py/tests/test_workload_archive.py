"""Source identity checked against real files, modes and malicious tar members."""
import hashlib
from io import BytesIO
import os
from pathlib import Path
import tarfile

import pytest

from livestack_node.workloads.archive import capture, file_digest, unpack
from livestack_node.workloads.model import WorkloadError


def test_private_snapshot_is_stable_and_preserves_executability(tmp_path):
    root = tmp_path/'source'
    root.mkdir()
    (root/'main.py').write_text('print("captured")\n')
    (root/'main.py').chmod(0o755)
    a = capture(root, ['main.py'], tmp_path/'a.tar', provenance={'commit': '123'})
    b = capture(root, ['main.py'], tmp_path/'b.tar', provenance={'commit': '123'})
    assert a['digest'] == b['digest']
    (root/'main.py').write_text('print("changed")\n')
    unpack(tmp_path/'a.tar', tmp_path/'private', a['digest'])
    assert (tmp_path/'private/main.py').read_text() == 'print("captured")\n'
    assert (tmp_path/'private/main.py').stat().st_mode & 0o111


def test_symlink_and_traversal_capture_are_refused(tmp_path):
    root = tmp_path/'source'
    root.mkdir()
    (tmp_path/'outside').write_text('private')
    (root/'external').symlink_to(tmp_path/'outside')
    for path in ['external', '../outside', '/outside']:
        with pytest.raises(WorkloadError):
            capture(root, [path], tmp_path/'a.tar')


@pytest.mark.parametrize('name,kind', [('../escape', tarfile.REGTYPE), ('/escape', tarfile.REGTYPE),
                                     ('symlink', tarfile.SYMTYPE), ('device', tarfile.CHRTYPE)])
def test_unsafe_archive_members_cannot_escape(tmp_path, name, kind):
    bundle = tmp_path/'unsafe.tar'
    with tarfile.open(bundle, 'w') as archive:
        info = tarfile.TarInfo(name)
        info.type = kind
        info.linkname = '/etc/passwd'
        info.size = 0
        archive.addfile(info, BytesIO())
    with pytest.raises(WorkloadError):
        unpack(bundle, tmp_path/'private', file_digest(bundle))
    assert not (tmp_path/'private').exists()
    assert not (tmp_path/'escape').exists()


def test_wrong_digest_never_publishes_directory(tmp_path):
    root = tmp_path/'source'
    root.mkdir()
    (root/'file').write_bytes(b'input')
    capture(root, ['file'], tmp_path/'a.tar')
    with pytest.raises(WorkloadError, match='digest'):
        unpack(tmp_path/'a.tar', tmp_path/'private', '0'*64)
    assert not (tmp_path/'private').exists()


def test_named_modes_give_the_archive_an_executable_checkout_gives(tmp_path):
    """A Windows checkout has no executable bit; the Git index names it instead."""
    executable, bare = tmp_path/'executable', tmp_path/'bare'
    for root in (executable, bare):
        root.mkdir()
        (root/'run.sh').write_bytes(b'#!/bin/sh\n')
        (root/'data').write_bytes(b'data\n')
    modes = {'run.sh': 0o755, 'data': 0o644}
    b = capture(bare, list(modes), tmp_path/'b.tar', modes=modes)
    assert [(r['path'], r['mode']) for r in b['manifest']['files']] == [('data', 0o644), ('run.sh', 0o755)]
    with tarfile.open(tmp_path/'b.tar') as archive:
        assert {m.name: m.mode for m in archive if m.name in modes} == modes
    if os.name != 'nt':
        (executable/'run.sh').chmod(0o755)
        a = capture(executable, list(modes), tmp_path/'a.tar')
        assert a['digest'] == b['digest']


@pytest.mark.parametrize('modes', [{}, {'file': 0o600}, {'file': 0o644, 'other': 0o644}])
def test_modes_that_do_not_name_exactly_the_files_are_refused(tmp_path, modes):
    root = tmp_path/'source'
    root.mkdir()
    (root/'file').write_bytes(b'input')
    with pytest.raises(WorkloadError, match='modes'):
        capture(root, ['file'], tmp_path/'a.tar', modes=modes)
    assert not (tmp_path/'a.tar').exists()


def test_an_archive_with_the_old_manifest_name_unpacks_and_one_with_both_is_refused(tmp_path):
    """Archives and submitters outlive the Harmony -> YakGrid rename."""
    root = tmp_path/'source'
    root.mkdir()
    (root/'main.py').write_text('x')
    capture(root, ['main.py'], tmp_path/'new.tar', provenance={'commit': '123'})

    def rewrite(target, names):
        with tarfile.open(tmp_path/'new.tar') as old, tarfile.open(tmp_path/target, 'w') as out:
            for member in old:
                body = old.extractfile(member).read()
                for name in (names if member.name == '.yakgrid-source.json' else [member.name]):
                    member.name = name
                    out.addfile(member, BytesIO(body))
        return file_digest(tmp_path/target)
    unpack(tmp_path/'old.tar', tmp_path/'tree', rewrite('old.tar', ['.harmony-source.json']))
    assert sorted(p.name for p in (tmp_path/'tree').iterdir()) == ['.harmony-source.json', 'main.py']
    with pytest.raises(WorkloadError, match='invalid source manifest'):
        unpack(tmp_path/'two.tar', tmp_path/'tree2', rewrite('two.tar', ['.harmony-source.json', '.yakgrid-source.json']))
