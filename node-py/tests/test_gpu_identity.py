"""A host's GPU is swapped, removed, added or unreadable, and the configuration still names the
old card (zz-dragon and zz-leaky, 2026-12-30). A fake `nvidia-smi` on PATH stands for the driver."""
import inspect
import json
import os
import re
import sys
import time

import pytest

from livestack_node import gpu_identity, process_node
from livestack_node.gpu_identity import LocalGpus, card_suffix, read_cards, settle_env
from livestack_node.hostbroker import HostBroker, LocalDeviceMeterPeer
from livestack_node.hostd import build_broker
from livestack_node.process_node import FootprintStore, ProcessNode

pytestmark = pytest.mark.skipif(os.name == 'nt', reason='the fake nvidia-smi is a shell script')

OLD = 'GPU-9742c582-fd59-9ed0-1a60-3ee2992c6909'
NEW = 'GPU-539d5052-dd3b-6b8e-82ea-15babac9167b'
THIRD = 'GPU-ad09a6ed-53fa-ab11-be9a-1ef205b05b97'
OLD_ID, NEW_ID, THIRD_ID = (f'box/{card_suffix(u)}' for u in (OLD, NEW, THIRD))


@pytest.fixture
def driver(tmp_path, monkeypatch):
    """driver(uuids..., on_bus=n, script=...) sets what the host has."""
    bin_ = tmp_path / 'bin'
    bin_.mkdir()
    monkeypatch.setenv('PATH', f"{bin_}:{os.environ['PATH']}")
    monkeypatch.setenv('LIVESTACK_MACHINE_ID', 'box')
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setattr(gpu_identity, '_said', set())
    for name in ('LIVESTACK_DEVICE_ID', 'LIVESTACK_NVML_GPU_UUID', 'CUDA_VISIBLE_DEVICES'):
        monkeypatch.delenv(name, raising=False)

    def set_(*uuids, on_bus=None, script=None):
        if script is None:
            rows = '\n'.join(f'  echo "{u}$more"' for u in uuids)
            script = (f'case "$*" in *uuid,memory.total*) more=", 32760, 32000";; esac\n'
                      f'case "$*" in *query-gpu=memory*) echo "32760, 32000"; exit 0;; esac\n{rows}\n'
                      + ('' if uuids else 'echo "No devices were found"; exit 6\n'))
        exe = bin_ / 'nvidia-smi'
        exe.write_text('#!/bin/sh\n' + script)
        exe.chmod(0o755)
        count = len(uuids) if on_bus is None else on_bus
        for module in (gpu_identity, process_node):
            monkeypatch.setattr(module, 'pci_nvidia_cards', lambda: count)
            monkeypatch.setattr(module, '_stuck_smi', [])
    return set_


UNREADABLE = {
    'error': 'echo "NVIDIA-SMI has failed because it could not communicate with the driver"; exit 9',
    'denied': 'echo "Failed to initialize NVML: Insufficient Permissions"; exit 4',
    'fell off, driver lists nothing': 'echo "No devices were found"; exit 6',
    'reset required': 'echo "[GPU requires reset]"',
}


def config(**over):
    return {**dict(host_id='box', node_id='box:1', kind='perception', port=0, worker_port=1,
                   argv=['/bin/false'], env={}, device_id=OLD_ID, gpu_uuid=OLD,
                   units=[{'kind': 'u', 'footprint': {'vram_bytes': 36}}], default_unit='u',
                   device_busy_check=False), **over}


def broker_with(*devices):
    b = HostBroker(device_config={}, default_capacity={'vram_bytes': 34_000_000_000, 'reserved': 0})
    b.local_gpus = LocalGpus({'box'}, log=lambda m: None)
    return [d.id for d in b._resolve_devices({d: 'box' for d in devices})]


def test_both_copies_are_the_same_code():
    def shared(module):
        text = inspect.getsource(module)
        return re.search(r'identical ---\n(.*?)# --- end shared', text, re.S).group(1)
    assert shared(gpu_identity) == shared(process_node)


# -- reading the driver ------------------------------------------------------

def test_the_three_answers(driver):
    driver(NEW)
    assert read_cards()[:2] == ('ok', {card_suffix(NEW): NEW})
    driver()
    assert read_cards()[0] == 'none'
    for script in UNREADABLE.values():
        driver(script=script, on_bus=1)
        assert read_cards()[0] == 'unreadable'
    driver(NEW, on_bus=2)           # one card answers, the other only shows on the bus
    assert read_cards()[:2] == ('unreadable', {card_suffix(NEW): NEW})


def test_without_a_card_the_driver_is_never_touched(driver, tmp_path):
    driver(script=f'echo x >> {tmp_path}/asked; exit 6', on_bus=0)
    gpus = LocalGpus({'box'}, log=lambda m: None)
    for _ in range(3):
        gpus.recheck()
        assert gpus.refuses(OLD_ID)
    node = ProcessNode(config())
    import asyncio
    for _ in range(3):
        asyncio.run(node.memory())
        node._memory = (0, None)
    assert not node.card_unreadable and not (tmp_path / 'asked').exists()


def test_a_card_nobody_recorded_is_used_after_a_boot_without_one(driver):
    driver()
    assert ProcessNode(config()).hold()
    driver(THIRD)                   # next boot: a new card, the configuration untouched
    node = ProcessNode(config())
    assert node.devices == (THIRD_ID,) and node.hold() is None and broker_with(THIRD_ID) == [THIRD_ID]
    auto = ProcessNode({k: v for k, v in config(device_candidates='auto').items()
                        if k not in ('device_id', 'gpu_uuid')})
    assert auto.devices == (THIRD_ID,) and auto.hold() is None


def test_a_hung_driver_is_unreadable_and_is_not_asked_twice(driver):
    driver(script='exec sleep 20', on_bus=1)
    t0 = time.monotonic()
    assert read_cards(timeout=0.3)[0] == 'unreadable'
    assert time.monotonic() - t0 < 5
    [stuck] = gpu_identity._stuck_smi
    stuck.wait(5)

    class Hung:
        def poll(self): return None
    gpu_identity._stuck_smi[:] = [Hung()]
    assert 'still hung' in read_cards()[2]


def test_no_driver_installed_is_none_only_without_a_card(driver, monkeypatch):
    driver()
    monkeypatch.setenv('PATH', '/nonexistent')
    assert read_cards()[0] == 'none'
    for module in (gpu_identity, process_node):
        monkeypatch.setattr(module, 'pci_nvidia_cards', lambda: 1)
    if sys.platform != 'darwin':
        assert read_cards()[0] == 'unreadable'


# -- the process node --------------------------------------------------------

def test_unchanged_card(driver, caplog):
    driver(OLD)
    node = ProcessNode(config())
    assert (node.devices, node.config['gpu_uuid'], node.hold(), node.renamed) == ((OLD_ID,), OLD, None, {})
    assert not caplog.records


def test_swapped_card(driver, caplog):
    driver(NEW)
    node = ProcessNode(config())
    assert (node.devices, node.config['gpu_uuid'], node.hold()) == ((NEW_ID,), NEW, None)
    assert node.owns((NEW_ID,)) and not node.owns((OLD_ID,))
    assert node.renamed == {OLD_ID: NEW_ID, OLD: NEW}       # for the worker's environment
    assert node.card_env(node.devices, None) == {
        'LIVESTACK_DEVICE_ID': NEW_ID, 'LIVESTACK_DEVICE_IDS': json.dumps([NEW_ID])}
    [record] = caplog.records
    assert OLD_ID in record.getMessage() and NEW_ID in record.getMessage()


def test_a_new_card_does_not_inherit_measured_footprints(driver):
    driver(OLD)
    path = process_node.footprints_path(config())
    FootprintStore(path).append('u', 1, vram_bytes=9_000_000_000, declared=36)   # names no card
    assert process_node.declared_vram(ProcessNode(config()).rows['u']) == 9_000_000_000
    driver(NEW)
    node = ProcessNode(config())
    assert process_node.declared_vram(node.rows['u']) == 36
    node.learn_need('u', {'vram_bytes': 7_000_000_000})
    # Its own samples are kept, and the old ones stay away once the configuration is corrected.
    for cfg in (config(), config(device_id=NEW_ID, gpu_uuid=NEW)):
        assert process_node.declared_vram(ProcessNode(cfg).rows['u']) == 7_000_000_000
    driver(OLD)
    assert process_node.declared_vram(ProcessNode(config()).rows['u']) == 36


def test_removed_card(driver):
    import asyncio
    driver()
    for cfg in (config(), {**config(device_candidates='auto'), 'device_id': None, 'gpu_uuid': None}):
        node = ProcessNode(cfg)             # starts, holds nothing, offers nothing

        async def ask():
            return await node.residence(), await node.capability()
        residence, capability = asyncio.run(ask())
        assert residence['units'] == [] and capability['units'] == []
        assert residence['device_id'] == 'box/no-gpu' and not capability['ready']
        assert OLD_ID not in json.dumps([residence['device_candidates'], residence['device_id']])
        assert node.hold()


@pytest.mark.parametrize('script', UNREADABLE.values(), ids=list(UNREADABLE))
def test_unreadable_driver_holds_and_recovers(driver, script):
    driver(script=script, on_bus=1)
    node = ProcessNode(config())
    assert node.devices == (OLD_ID,) and 'cannot be read' in node.hold()
    node.recheck_card()
    assert 'cannot be read' in node.hold()
    driver(NEW)
    node.recheck_card()
    assert node.hold() is None and node.devices == (NEW_ID,) and not node.card_unreadable


def test_multi_card(driver):
    driver(OLD, THIRD)
    assert ProcessNode(config()).devices == (OLD_ID,)
    auto = ProcessNode({k: v for k, v in config(device_candidates='auto').items()
                        if k not in ('device_id', 'gpu_uuid')})
    assert list(auto.cards) == [OLD_ID, THIRD_ID] and auto.hold() is None
    listed = [{'id': OLD_ID, 'uuid': OLD}, {'id': THIRD_ID, 'uuid': THIRD}]
    assert list(ProcessNode(config(device_candidates=listed)).cards) == [OLD_ID, THIRD_ID]
    driver(NEW, THIRD)              # which one replaced it is not for us to guess
    node = ProcessNode(config())
    assert node.devices == ('box/no-gpu',) and NEW in node.hold() and THIRD in node.hold()
    driver(THIRD, on_bus=2)         # the named card may be the one that does not answer
    assert 'cannot be read' in ProcessNode(config()).hold()


def test_a_host_hold_survives_a_swap(driver, tmp_path):
    driver(NEW)
    gate = tmp_path / 'health.json'
    gate.write_text('{"state": "held", "reason": "gpu failed"}')
    node = ProcessNode(config(host_health_file=str(gate)))
    assert node.devices == (NEW_ID,) and 'gpu failed' in node.hold()
    assert json.loads(gate.read_text())['state'] == 'held'


def test_ids_that_name_no_card_here_never_ask_the_driver(driver, monkeypatch):
    driver()
    monkeypatch.setattr(process_node, 'read_cards', lambda *a: pytest.fail('asked the driver'))
    for device in ('box/mlx0', 'box/cpu', 'elsewhere/deadbeef'):
        node = ProcessNode(config(device_id=device, gpu_uuid=None))
        assert node.devices == (device,) and node.hold() is None


# -- the host broker ---------------------------------------------------------

def test_the_broker_plans_only_on_cards_that_are_here(driver):
    every = (OLD_ID, NEW_ID, 'box/cpu', 'box/no-gpu', 'elsewhere/deadbeef')
    driver(NEW)
    assert broker_with(*every) == sorted([NEW_ID, 'box/cpu', 'elsewhere/deadbeef'])
    driver()
    assert broker_with(*every) == ['box/cpu', 'elsewhere/deadbeef']
    driver(script='exit 9', on_bus=1)
    assert broker_with(*every) == ['box/cpu', 'elsewhere/deadbeef']
    driver(OLD, NEW)
    assert broker_with(OLD_ID, NEW_ID) == sorted([OLD_ID, NEW_ID])


def test_the_broker_recovers_when_the_driver_reads(driver):
    driver(script='exit 9', on_bus=1)
    gpus = LocalGpus({'box'}, log=lambda m: None)
    assert 'cannot be read' in gpus.refuses(NEW_ID)
    driver(NEW)
    gpus.recheck()
    assert gpus.refuses(NEW_ID) is None and 'not in this host' in gpus.refuses(OLD_ID)


def test_device_meters_follow_the_cards(driver):
    def meters(configured):
        said = []
        return LocalGpus({'box'}, log=said.append).meters(configured), said
    driver(OLD)
    assert meters({OLD_ID: 0}) == ({OLD_ID: 0}, [])
    driver(NEW)
    got, [said] = meters({OLD_ID: 0})
    assert got == {NEW_ID: NEW} and OLD_ID in said and NEW in said
    driver()
    assert meters({OLD_ID: 0})[0] == {}
    driver(OLD, THIRD)
    assert meters({OLD_ID: 0, THIRD_ID: 1}) == ({OLD_ID: 0, THIRD_ID: 1}, [])
    driver(THIRD)                   # index 1 is no longer the third card
    assert meters({OLD_ID: 0, THIRD_ID: 1})[0] == {THIRD_ID: THIRD}
    [peer] = build_broker([], device_meters={THIRD_ID: THIRD}).peers
    assert isinstance(peer, LocalDeviceMeterPeer)
    assert peer.device_capacity() == {'vram_bytes': 32760 * 1048576}


# -- a server that names its card in the environment -------------------------

def test_the_environment_is_brought_to_the_present_card(driver, monkeypatch):
    from livestack_node.facade import resolve_device_id
    from livestack_node.meters import auto_meter
    monkeypatch.setenv('LIVESTACK_DEVICE_ID', OLD_ID)
    monkeypatch.setenv('LIVESTACK_NVML_GPU_UUID', OLD)
    monkeypatch.setenv('CUDA_VISIBLE_DEVICES', OLD)
    driver(OLD)
    assert resolve_device_id('box') == OLD_ID
    driver(NEW)
    assert resolve_device_id('box') == NEW_ID
    assert os.environ['CUDA_VISIBLE_DEVICES'] == os.environ['LIVESTACK_NVML_GPU_UUID'] == NEW
    assert auto_meter(NEW_ID)()['capacity'] == {'vram_bytes': 32760 * 1048576}


def test_the_environment_of_a_host_without_the_card(driver, monkeypatch):
    monkeypatch.setenv('LIVESTACK_DEVICE_ID', OLD_ID)
    said = []
    driver(script='exit 9', on_bus=1)
    assert settle_env({'box'}, said.append) == OLD_ID       # unknown is not gone
    driver()
    assert [settle_env({'box'}, said.append) for _ in range(3)] == ['box/no-gpu'] * 3
    assert len(said) == 2                                   # one line each
