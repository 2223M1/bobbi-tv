"""Optional local Vosk recognizer, isolated from Kodi's C++ ABI.

The native keyboard starts this process only after a user action. No audio is
written to disk. --wav is a standalone decoder check, never used by Kodi.
"""
import argparse
import ctypes as C
import ctypes.util
import json
import math
import os
from pathlib import Path
import signal
import sys
import time
import wave


MAX_ALTERNATIVES = 8
SAMPLE_RATE = 16000


class VoiceError(Exception):
    pass


def emit(event, **values):
    print(json.dumps(dict(event=event, **values), ensure_ascii=False), flush=True)


def configuration(path):
    path = Path(path)
    if not path.is_file() or path.stat().st_size > 8192:
        raise VoiceError('service_unavailable')
    values = json.loads(path.read_text(encoding='utf-8'))
    if values.get('enabled') is not True:
        raise VoiceError('service_unavailable')
    for key in ('library', 'model'):
        value = values.get(key)
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise VoiceError('invalid_configuration')
    if not Path(values['library']).is_file() or not Path(values['model']).is_dir():
        raise VoiceError('service_unavailable')
    device = values.get('capture_device')
    if not isinstance(device, str) or not device or len(device) > 256 or '\x00' in device:
        raise VoiceError('invalid_configuration')
    for key, default, maximum in (('start_timeout', 8, 15), ('max_seconds', 15, 30)):
        value = values.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 1 <= value <= maximum:
            raise VoiceError('invalid_configuration')
        values[key] = value
    return values


class Decoder:
    """Use Vosk's supported C API to obtain real alternative hypotheses."""
    def __init__(self, values):
        self.model = self.recognizer = None
        self.lib = C.CDLL(values['library'])
        declarations = {
            'vosk_set_log_level': (None, [C.c_int]),
            'vosk_model_new': (C.c_void_p, [C.c_char_p]),
            'vosk_model_free': (None, [C.c_void_p]),
            'vosk_recognizer_new': (C.c_void_p, [C.c_void_p, C.c_float]),
            'vosk_recognizer_free': (None, [C.c_void_p]),
            'vosk_recognizer_set_max_alternatives': (None, [C.c_void_p, C.c_int]),
            'vosk_recognizer_accept_waveform': (C.c_int, [C.c_void_p, C.c_char_p, C.c_int]),
            'vosk_recognizer_partial_result': (C.c_char_p, [C.c_void_p]),
            'vosk_recognizer_result': (C.c_char_p, [C.c_void_p]),
            'vosk_recognizer_final_result': (C.c_char_p, [C.c_void_p]),
        }
        for name, (result, args) in declarations.items():
            fn = getattr(self.lib, name)
            fn.restype, fn.argtypes = result, args
        self.lib.vosk_set_log_level(-1)
        self.model = self.lib.vosk_model_new(os.fsencode(values['model']))
        if not self.model:
            raise VoiceError('model_unavailable')
        self.recognizer = self.lib.vosk_recognizer_new(self.model, SAMPLE_RATE)
        if not self.recognizer:
            self.close()
            raise VoiceError('model_unavailable')
        self.lib.vosk_recognizer_set_max_alternatives(self.recognizer, MAX_ALTERNATIVES)

    def accept(self, pcm):
        result = self.lib.vosk_recognizer_accept_waveform(self.recognizer, pcm, len(pcm))
        if result < 0:
            raise VoiceError('recognition_failed')
        return bool(result)

    def has_speech(self):
        value = self.lib.vosk_recognizer_partial_result(self.recognizer)
        return bool(json.loads(value).get('partial', '').strip())

    def results(self, endpoint=False):
        fn = self.lib.vosk_recognizer_result if endpoint else self.lib.vosk_recognizer_final_result
        result = json.loads(fn(self.recognizer))
        alternatives = result.get('alternatives')
        if not isinstance(alternatives, list):
            alternatives = [result]
        choices = []
        for row in alternatives[:MAX_ALTERNATIVES]:
            text = row.get('text') if isinstance(row, dict) else None
            if not isinstance(text, str) or len(text.encode('utf-8')) > 480:
                continue
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
                continue
            text = text.strip()
            if text and text not in choices:
                choices.append(text)
        return choices

    def close(self):
        if self.recognizer:
            self.lib.vosk_recognizer_free(self.recognizer)
            self.recognizer = None
        if self.model:
            self.lib.vosk_model_free(self.model)
            self.model = None


class Capture:
    """Nonblocking ALSA capture, opened only inside an explicit voice request."""
    def __init__(self, device):
        self.handle = C.c_void_p()
        self.lib = C.CDLL(ctypes_library('asound', 'libasound.so.2'))
        for name, result, args in (
            ('snd_pcm_open', C.c_int, [C.POINTER(C.c_void_p), C.c_char_p, C.c_int, C.c_int]),
            ('snd_pcm_set_params', C.c_int, [C.c_void_p, C.c_int, C.c_int, C.c_uint, C.c_uint, C.c_int, C.c_uint]),
            ('snd_pcm_readi', C.c_long, [C.c_void_p, C.c_void_p, C.c_ulong]),
            ('snd_pcm_prepare', C.c_int, [C.c_void_p]),
            ('snd_pcm_drop', C.c_int, [C.c_void_p]),
            ('snd_pcm_close', C.c_int, [C.c_void_p]),
        ):
            fn = getattr(self.lib, name)
            fn.restype, fn.argtypes = result, args
        # CAPTURE=1, NONBLOCK=1, S16_LE=2, RW_INTERLEAVED=3.
        if self.lib.snd_pcm_open(C.byref(self.handle), device.encode(), 1, 1) < 0:
            raise VoiceError('capture_unavailable')
        if self.lib.snd_pcm_set_params(self.handle, 2, 3, 1, SAMPLE_RATE, 1, 100000) < 0:
            self.close()
            raise VoiceError('capture_unavailable')

    def read(self):
        buffer = C.create_string_buffer(3200)
        frames = self.lib.snd_pcm_readi(self.handle, buffer, 1600)
        if frames in (0, -11):  # Empty/EAGAIN: keep time limits responsive without spinning.
            time.sleep(.02)
            return b''
        if frames == -32:  # EPIPE: recover from an overrun without saving audio.
            if self.lib.snd_pcm_prepare(self.handle) < 0:
                raise VoiceError('capture_failed')
            return b''
        if frames < 0:
            raise VoiceError('capture_failed')
        return buffer.raw[:frames * 2]

    def close(self):
        if self.handle:
            self.lib.snd_pcm_drop(self.handle)
            self.lib.snd_pcm_close(self.handle)
            self.handle = C.c_void_p()


def ctypes_library(name, fallback):
    # CoreELEC may omit ldconfig; the versioned system soname is sufficient.
    try:
        return C.util.find_library(name) or fallback
    except (AttributeError, OSError):
        return fallback


def recognize(values, wav_path=None):
    decoder = Decoder(values)
    source = None
    try:
        if wav_path:
            source = wave.open(str(wav_path), 'rb')
            if (source.getnchannels(), source.getsampwidth(), source.getframerate()) != (1, 2, SAMPLE_RATE):
                raise VoiceError('invalid_test_audio')
            read = lambda: source.readframes(1600)
        else:
            source = Capture(values['capture_device'])
            read = source.read
        emit('ready', input='fixed_wav' if wav_path else 'alsa_capture')
        started = time.monotonic()
        heard = endpoint = False
        sample_bytes = 0
        while time.monotonic() - started < values['max_seconds']:
            pcm = read()
            if wav_path and not pcm:
                break
            if not pcm:
                if not heard and time.monotonic() - started >= values['start_timeout']:
                    break
                continue
            sample_bytes += len(pcm)
            if sample_bytes > SAMPLE_RATE * 2 * values['max_seconds']:
                break
            endpoint = decoder.accept(pcm)
            heard = heard or endpoint or decoder.has_speech()
            if endpoint:
                break
            if not heard and time.monotonic() - started >= values['start_timeout']:
                break
        choices = decoder.results(endpoint)
    finally:
        if source:
            source.close()
        decoder.close()
    # ALSA is closed before the GUI receives alternatives.
    return choices


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--wav', type=Path, help='standalone fixed-file decoder test; no capture')
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        choices = recognize(configuration(args.config), args.wav)
        emit('results', alternatives=choices)
        return 0
    except (VoiceError, OSError, ValueError, AttributeError, TypeError, KeyError) as error:
        reason = str(error) if isinstance(error, VoiceError) else 'service_unavailable'
        emit('error', reason=reason)
        return 1


if __name__ == '__main__':
    sys.exit(main())
