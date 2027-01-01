import hashlib
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


@pytest.fixture
def staging():
    path = Path(__file__).parents[1]/'deploy/windows/stage-models.py'
    spec = importlib.util.spec_from_file_location('windows_model_staging', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_seed_inventory_order_is_identical_on_windows_and_linux(staging, tmp_path):
    for name in ['config.json', 'README.md', 'model.safetensors']:
        (tmp_path/name).write_bytes(b'fixture')
    records = staging.inventory(tmp_path)
    assert [record['path'] for record in records] == ['README.md', 'config.json', 'model.safetensors']
    assert all(record['sha256'] == hashlib.sha256(b'fixture').hexdigest() for record in records)


def test_config_only_snapshot_does_not_count_as_weights(staging, tmp_path):
    (tmp_path/'config.yaml').write_text('pipeline: diarization')
    with pytest.raises(ValueError, match='no model weights'):
        staging.inventory(tmp_path)
    assert len(staging.inventory(tmp_path, require_weights=False)) == 1


def test_same_size_content_change_changes_the_inventory_hash(staging, tmp_path):
    model = tmp_path/'model.safetensors'
    model.write_bytes(b'first')
    before = staging.inventory(tmp_path)
    model.write_bytes(b'other')
    after = staging.inventory(tmp_path)
    assert before[0]['bytes'] == after[0]['bytes']
    assert before[0]['sha256'] != after[0]['sha256']


def test_retry_cannot_silently_replace_an_explicit_model_revision(staging, tmp_path, monkeypatch):
    pin = tmp_path/'asr-pin.json'
    pin.write_text(json.dumps({'repo': 'fixture/model', 'revision': '0'*40}))
    specs = tmp_path/'input.json'
    specs.write_text(json.dumps([{'name': 'asr', 'repo': 'fixture/model', 'revision': '1'*40}]))
    downloads = []
    def download(**kwargs):
        downloads.append(kwargs)
        raise RuntimeError('unexpected download')
    monkeypatch.setitem(sys.modules, 'huggingface_hub', SimpleNamespace(HfApi=lambda: None, snapshot_download=download))
    monkeypatch.setattr(sys, 'argv', ['stage-models.py', '--root', str(tmp_path), '--models', str(specs)])
    with pytest.raises(SystemExit):
        staging.main()
    assert downloads == []
    assert 'requested revision' in json.loads((tmp_path/'asr-receipt.json').read_text())['error']


def test_retry_uses_the_saved_pin_without_requesting_new_upstream_metadata(staging, tmp_path, monkeypatch):
    (tmp_path/'tts-pin.json').write_text(json.dumps({'repo': 'fixture/model', 'revision': '0'*40}))
    specs = tmp_path/'input.json'
    specs.write_text(json.dumps([{'name': 'tts', 'repo': 'fixture/model'}]))
    requests, downloads = [], []
    def metadata(repo):
        requests.append(repo)
        raise RuntimeError('upstream is offline')
    def download(**kwargs):
        downloads.append(kwargs)
        raise RuntimeError('snapshot not available in this fixture')
    monkeypatch.setitem(sys.modules, 'huggingface_hub', SimpleNamespace(
        HfApi=lambda: SimpleNamespace(model_info=metadata), snapshot_download=download))
    monkeypatch.setattr(sys, 'argv', ['stage-models.py', '--root', str(tmp_path), '--models', str(specs)])
    with pytest.raises(SystemExit):
        staging.main()
    assert requests == []
    assert downloads[0]['revision'] == '0'*40
