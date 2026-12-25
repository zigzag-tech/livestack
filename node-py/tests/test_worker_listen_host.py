"""Every worker a process node starts binds where the node says (LIVESTACK_LISTEN_HOST,
127.0.0.1): the node refuses a worker listening on every interface
(process_node_worker_must_listen_on_loopback). xc-tower 2026-12-04: the perception workers on
main bound 0.0.0.0 and every warm failed; the hand overlay that set the host was never landed."""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1] / "livestack_node"


def test_no_worker_binds_every_interface_unconditionally():
    offenders = [str(p.relative_to(ROOT)) for p in ROOT.rglob("*.py")
                 if re.search(r'uvicorn\.run\([^)]*host="0\.0\.0\.0"', p.read_text(), re.S)]
    assert offenders == []
