"""WorkloadStore must work when livestack_node is imported from a zip (benchday's pinned runtime.zip)."""
import subprocess
import sys
import zipfile
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / 'livestack_node'


def test_store_reads_schema_from_a_zipped_package(tmp_path):
    archive = tmp_path / 'runtime.zip'
    with zipfile.ZipFile(archive, 'w') as z:
        for f in PACKAGE.rglob('*'):
            if f.is_file() and f.suffix in ('.py', '.sql', '.json') and '__pycache__' not in f.parts:
                z.write(f, f.relative_to(PACKAGE.parent).as_posix())
    probe = ('import sys; sys.path.insert(0, sys.argv[1]);'
             'from livestack_node.workloads.store import WorkloadStore;'
             'assert ".zip" in sys.modules["livestack_node"].__file__;'
             'WorkloadStore(sys.argv[2], handlers={"t.v1"})')
    run = subprocess.run([sys.executable, '-I', '-c', probe, str(archive), str(tmp_path / 'a.db')],
                         capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stderr[-2000:]
