"""Real native import/codec/CPU component checks; never GPU qualification."""
import argparse
import importlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import wave


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--kind', choices=('asr', 'tts', 'image'), required=True)
    parser.add_argument('--source-root', required=True)
    parser.add_argument('--asr-source')
    parser.add_argument('--tts-source')
    parser.add_argument('--root', required=True)
    args = parser.parse_args()
    source, root = Path(args.source_root), Path(args.root)
    asr_source = Path(args.asr_source) if args.asr_source else source/'polyasr'
    tts_source = Path(args.tts_source) if args.tts_source else source/'polytts'
    os.environ.update(LIVESTACK_REGISTER='0', LIVESTACK_MESH_ENABLED='0',
                      LIVESTACK_ACT_SAMPLE_S='0', HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1',
                      HF_HUB_CACHE=str(root/'models/runtime-hub'),
                      PYTHONUNBUFFERED='1')
    report = {'kind': args.kind, 'qualified': False, 'gpu_qualified': False, 'checks': {}}
    ffmpeg_receipt = json.loads((root/'state/ffmpeg-bin.json').read_text(encoding='utf-8-sig'))
    os.environ['PATH'] = ffmpeg_receipt['bin']+os.pathsep+os.environ.get('PATH', '')

    def check(name, fn):
        try:
            report['checks'][name] = {'ok': True, 'result': fn()}
        except (Exception, SystemExit) as error:
            report['checks'][name] = {'ok': False, 'error': f'{type(error).__name__}: {error}'[:3000]}

    def imports():
        names = {'asr': ['torch', 'torchaudio', 'torchvision', 'qwen_asr', 'silero_vad',
                         'resemblyzer', 'onnxruntime', 'pyannote.audio', 'soundfile', 'shared_py'],
                 'tts': ['torch', 'torchaudio', 'qwen_tts', 'voxcpm', 'soundfile', 'shared_py'],
                 'image': ['torch', 'diffusers', 'transformers', 'bitsandbytes',
                           'livestack_node.imagegen.klein', 'shared_py']}[args.kind]
        versions = {}
        for name in names:
            module = importlib.import_module(name)
            versions[name] = str(getattr(module, '__version__', 'unknown'))
        import torch
        versions.update(cuda_build=torch.version.cuda, cuda_available=torch.cuda.is_available())
        return versions
    check('native_imports', imports)

    def codec():
        import numpy as np
        import soundfile as sf
        import torchaudio
        ffmpeg = str(Path(ffmpeg_receipt['bin'])/'ffmpeg.exe')
        with tempfile.TemporaryDirectory() as directory:
            wav, flac = Path(directory)/'fixture.wav', Path(directory)/'fixture.flac'
            pcm = (np.sin(np.arange(16000)*2*np.pi*440/16000)*1000).astype('<i2')
            with wave.open(str(wav), 'wb') as audio:
                audio.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
                audio.writeframes(pcm.tobytes())
            result = subprocess.run([ffmpeg, '-nostdin', '-y', '-i', str(wav), str(flac)],
                                    capture_output=True, timeout=30)
            if result.returncode:
                raise RuntimeError(result.stderr.decode(errors='replace')[-2000:])
            decoded, rate = sf.read(flac, dtype='int16')
            if rate != 16000 or not np.array_equal(decoded, pcm):
                raise RuntimeError('lossless native FFmpeg/soundfile roundtrip mismatch')
            tensor, tensor_rate = torchaudio.load(str(flac))
            if tensor_rate != 16000 or not np.allclose(tensor.numpy()[0], pcm/32768, atol=1/32768):
                raise RuntimeError('native TorchAudio/TorchCodec shared-library decode mismatch')
        return {'frames': 16000, 'rate': 16000, 'ffmpeg': ffmpeg}
    if args.kind in ('asr', 'tts'):
        check('native_codec', codec)

    def import_server(path, name):
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module

    if args.kind == 'asr':
        sys.path[:0] = [str(asr_source/'cuda'), str(asr_source)]
        os.environ['POLYASR_WARM_ON_START'] = '0'
        def asr_components():
            import torch
            import webrtcvad
            from runtime_preflight import validate_pytorch_stack
            from resemblyzer import VoiceEncoder
            from silero_vad import load_silero_vad, get_speech_timestamps
            versions = validate_pytorch_stack()
            if webrtcvad.Vad(2).is_speech(bytes(960), 16000):
                raise RuntimeError('VAD labelled silence as speech')
            vad = load_silero_vad(onnx=True)
            if get_speech_timestamps(torch.zeros(16000), vad, sampling_rate=16000):
                raise RuntimeError('Silero VAD labelled silence as speech')
            encoder = VoiceEncoder(device='cpu')
            versions['encoder_device'] = str(next(encoder.parameters()).device)
            return versions
        check('native_asr_cpu_components', asr_components)
        check('existing_asr_server_import', lambda: bool(import_server(
            asr_source/'cuda/server.py', 'windows_asr_import_smoke').app))
    elif args.kind == 'tts':
        sys.path.insert(0, str(tts_source))
        # Import-only smoke check: no ASGI startup and no CPU synthesis. This flag
        # belongs only to this test process, never the deployed service config.
        os.environ.update(POLYTTS_RUNTIME='pytorch', POLYTTS_ALLOW_CPU='1',
                          POLYTTS_DEFAULT_RESIDENCY='UNPINNED',
                          POLYTTS_MODELS_DIR=str(root/'models/tts'),
                          POLYTTS_VOICES_DIR=str(root/'voices'))
        def tts_server():
            module = import_server(tts_source/'server.py', 'windows_tts_import_smoke')
            if module.MODELS_DIR != root/'models/tts':
                raise RuntimeError('server ignored the external model directory')
            return {'external_models': str(module.MODELS_DIR), 'runtime': module.RUNTIME}
        check('existing_tts_server_import', tts_server)
    else:
        def image_components():
            from diffusers import Flux2KleinPipeline, Flux2Transformer2DModel
            from livestack_node.imagegen.worker import create_app
            return {'pipeline': Flux2KleinPipeline.__name__, 'transformer': Flux2Transformer2DModel.__name__}
        check('existing_image_worker_import', image_components)

    report['state'] = ('software-smoke-passed' if all(value['ok'] for value in report['checks'].values())
                       else 'software-error')
    (root/'state'/(args.kind+'-runtime-verification.json')).write_text(json.dumps(report, indent=2))
    print(json.dumps(report))
    if report['state'] != 'software-smoke-passed':
        raise SystemExit(1)


if __name__ == '__main__':
    main()
