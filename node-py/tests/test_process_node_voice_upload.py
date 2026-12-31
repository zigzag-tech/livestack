"""A voice upload must warm the engine that will serve the registered voice."""
import asyncio

import httpx
import pytest
from fastapi import HTTPException

from livestack_node.process_node import ProcessNode


def choose(engine=None, *, boundary=None, **kwargs):
    parts = [('audio', ('voice.wav', b'engine=qwen\x00\xff' * 7000, 'audio/wav')),
             ('ref_text', (None, 'engine=qwen'))]
    if engine is not None:
        parts.append(('engine', (None, engine)))
    r = httpx.Request('POST', 'http://local/voices', files=parts)
    node = ProcessNode(dict(kind='polytts', default_unit='voxcpm', worker_port=28100,
                            units=[dict(kind='voxcpm'), dict(kind='qwen'),
                                   dict(kind='drama3_unconditioned', engine='drama3')]))
    body = bytearray(r.read())
    if boundary:
        old = r.headers['content-type'].split('boundary=')[1]
        body = body.replace(old.encode(), boundary.encode())
        r.headers['content-type'] = f'multipart/form-data; boundary="{boundary}"'
    original = bytes(body)
    result = asyncio.run(node.choose('/voices', body, r.headers['content-type'], **kwargs))
    assert body == original
    return result


def test_voice_upload_uses_explicit_engine_after_binary_audio():
    assert choose('qwen') == 'qwen'
    assert choose('qwen', boundary='json-ref-clip') == 'qwen'
    assert choose('drama3') == 'drama3_unconditioned'


def test_voice_upload_ignores_text_and_preserves_routing_priority():
    assert choose() == 'voxcpm'
    assert choose('qwen', headers={'X-YakGrid-Unit': 'voxcpm'}) == 'voxcpm'


def test_voice_upload_rejects_unsupported_engine_before_warming():
    with pytest.raises(HTTPException) as exc:
        choose('absent')
    assert exc.value.status_code == 400


def test_voice_upload_requires_a_valid_boundary():
    node = ProcessNode(dict(kind='polytts', default_unit='voxcpm', worker_port=28100,
                            units=[dict(kind='voxcpm'), dict(kind='qwen')]))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(node.choose('/voices', b'bad', 'multipart/form-data'))
    assert exc.value.status_code == 400
