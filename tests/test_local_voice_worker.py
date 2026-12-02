"""Resource and fallback boundaries; real ASR is validated by fixed-audio evidence."""
import importlib.util
import json
from pathlib import Path
import sys
import wave

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def worker():
    spec = importlib.util.spec_from_file_location('local_voice_worker', ROOT /
        'addons/script.module.bobbi.platform/lib/bobbi_platform/voice_worker.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('kind', ['missing', 'disabled', 'bad_library'])
def test_unavailable_worker_never_opens_capture(worker, tmp_path, monkeypatch, capsys, kind):
    config = tmp_path / 'profile-private.json'
    library = tmp_path / 'private-invalid-library.so'
    library.write_text('not a native library')
    model = tmp_path / 'private-model'
    model.mkdir()
    if kind != 'missing':
        config.write_text(json.dumps(dict(enabled=kind != 'disabled', library=str(library),
            model=str(model), capture_device='explicit-test-device')))
    monkeypatch.setattr(worker, 'Capture', lambda *_: pytest.fail('fallback opened capture'))
    monkeypatch.setattr(worker.signal, 'signal', lambda *_: None)
    monkeypatch.setattr(sys, 'argv', ['voice_worker', '--config', str(config)])
    assert worker.main() == 1
    output = capsys.readouterr().out
    assert json.loads(output) == {'event': 'error', 'reason': 'service_unavailable'}
    assert str(tmp_path) not in output


def test_capture_and_decoder_close_when_capture_fails(worker, monkeypatch):
    closed = []
    class Decoder:
        def __init__(self, _): pass
        def close(self): closed.append('decoder')
    class Capture:
        def __init__(self, _): pass
        def read(self): raise worker.VoiceError('capture_failed')
        def close(self): closed.append('capture')
    monkeypatch.setattr(worker, 'Decoder', Decoder)
    monkeypatch.setattr(worker, 'Capture', Capture)
    with pytest.raises(worker.VoiceError, match='capture_failed'):
        worker.recognize(dict(capture_device='explicit-test-device', max_seconds=1, start_timeout=1))
    assert closed == ['capture', 'decoder']


def test_fixed_wav_mode_never_opens_capture(worker, tmp_path, monkeypatch):
    audio = tmp_path / 'silence.wav'
    with wave.open(str(audio), 'wb') as output:
        output.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        output.writeframes(bytes(3200))
    closed = []
    class Decoder:
        def __init__(self, _): pass
        def accept(self, _): return False
        def has_speech(self): return False
        def results(self, _): return []
        def close(self): closed.append('decoder')
    monkeypatch.setattr(worker, 'Decoder', Decoder)
    monkeypatch.setattr(worker, 'Capture', lambda *_: pytest.fail('WAV check opened capture'))
    assert worker.recognize(dict(max_seconds=1, start_timeout=1), audio) == []
    assert closed == ['decoder']
