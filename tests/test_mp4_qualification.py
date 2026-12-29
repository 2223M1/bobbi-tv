"""Container-only preparation on a stock installation with no demux tool."""
import hashlib
import json
from pathlib import Path
import shutil
from struct import pack
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'addons/script.module.bobbi.core/lib'))
from bobbi_core import media_probe as media


def box(name, payload):
    return pack('>I4s', 8 + len(payload), name) + payload


def full(*values):
    return pack('>I' + 'I' * len(values), 0, *values)


def movie(start, *, codec=b'hvc1', width=3840, length=1800, wide=False,
          handler=b'vide', flags=1, ref=1, samples=1800, duplicate=False, edits=b''):
    def clock(name, padding):
        stamps = (pack('>IQQIQ', 1 << 24, 0, 0, 1000, length * 1000) if wide
                  else full(0, 0, 1000, length * 1000))
        return box(name, stamps + bytes(padding))
    tkhd = box(b'tkhd', pack('>IIIIII', flags, 0, 0, 1, 0, 1800000) + bytes(52)
               + pack('>II', width << 16, 2160 << 16))
    hdlr = box(b'hdlr', full(0) + handler + bytes(12))
    dref = box(b'dinf', box(b'dref', full(1) + box(b'url ', pack('>I', ref))))
    entry = box(codec, bytes(6) + pack('>H', 1) + bytes(16) + pack('>HH', width, 2160) + bytes(50))
    stsd = box(b'stsd', full(1) + entry)
    tables = (box(b'stsz', full(1, samples)) + box(b'stsc', full(1, 1, 1800, 1))
              + box(b'stts', full(1, 1800, 1000))
              + (box(b'co64', full(1) + pack('>Q', start)) if wide else box(b'stco', full(1, start))))
    minf = box(b'minf', dref + box(b'stbl', stsd + tables))
    track = box(b'trak', tkhd + edits + box(b'mdia', clock(b'mdhd', 4) + hdlr + minf))
    return box(b'moov', clock(b'mvhd', 80) + track * (2 if duplicate else 1))


FTYP = box(b'ftyp', b'M4V ' + bytes(4) + b'isom')
DATA = box(b'mdat', bytes(1800))
START = len(FTYP) + 8


def test_tail_movie_after_eight_gibibytes_uses_only_two_exact_ranges(monkeypatch):
    prefix = FTYP + pack('>I4sQ', 1, b'mdat', 2**33 + 16)
    offset = len(prefix) + 2**33
    tail = movie(offset - 1800, wide=True)
    size = offset + len(tail)
    calls = []
    digest = hashlib.sha256()

    def read(start, end):
        assert not media._LANE.acquire(blocking=False)
        calls.append((start, end))
        if start == 0:
            assert end == 16383
            value = prefix.ljust(end + 1, b'\0')
        else:
            assert (start, end) == (offset, size - 1)
            value = tail
        digest.update(pack('>QI', start, len(value)) + value)
        yield value

    monkeypatch.setattr(media, '_probe', lambda *a, **k: pytest.fail('called a subprocess'))
    result = media.qualification_probe(None, size, read)
    assert result['duration'] == 1800 and result['method'] == 'mp4_container_header'
    assert result['coverage'] == 'moov_and_mdat' and 'media_profile' not in result
    assert result['streams'] == [dict(codec_type='video', codec_name='hevc', width=3840, height=2160)]
    assert result['requests'] == len(calls) == 2 and result['read_bytes'] == 16384 + len(tail)
    assert result['probe_sha256'] == digest.hexdigest()


@pytest.mark.parametrize('codec,expected', [(b'avc1', 'h264'), (b'av01', 'av1'), (b'dvhe', 'hevc')])
def test_faststart_small_movie_never_charges_more_than_the_file(codec, expected):
    raw = FTYP + movie(START + len(movie(0)), codec=codec) + DATA
    result = media.probe(None, len(raw), lambda start, end: [raw[start:end + 1]])
    assert result['streams'][0]['codec_name'] == expected
    assert result['requests'] == 1 and result['read_bytes'] == len(raw)


@pytest.mark.parametrize('raw', [
    FTYP + DATA, FTYP + movie(START), FTYP + box(b'mdat', movie(START)),
    FTYP + DATA + movie(START)[:-1], FTYP + DATA + movie(START) * 2,
    FTYP + DATA + movie(START, duplicate=True), FTYP + DATA + movie(START, flags=0),
    FTYP + DATA + movie(START, ref=0), FTYP + DATA + movie(START, width=0),
    FTYP + DATA + movie(START, handler=b'soun'), FTYP + DATA + movie(START, codec=b'encv'),
    FTYP + DATA + movie(START, samples=1), FTYP + DATA + movie(START, length=0),
    FTYP + DATA + movie(START, length=2000), FTYP + DATA + movie(0),
    FTYP + DATA + movie(START + 1799),
    FTYP + DATA + movie(START, edits=box(b'edts', box(b'elst', full(1, 1800000, 0, 0)))),
    FTYP + DATA + movie(START) + box(b'moof', b''), FTYP + pack('>I4sQ', 1, b'moov', 2**63),
    FTYP + DATA + movie(START) + b'!', b'<html>Login required</html>',
], ids=lambda value: hashlib.sha256(value).hexdigest()[:8])
def test_untrusted_ambiguous_or_external_headers_are_never_qualified(raw):
    with pytest.raises(media.ProbeError) as failure:
        media.qualification_probe(None, len(raw), lambda start, end: [raw[start:end + 1]])
    assert failure.value.metrics['read_bytes'] == len(raw)
    assert failure.value.metrics['requests'] == 1


@pytest.mark.parametrize('failure,code', [('cancel', 'CANCELLED'), ('short', 'TRUNCATED_RANGE'),
                                          ('io', 'EXACT_RANGE_UNAVAILABLE')])
def test_no_external_retry_after_io_or_cancellation(failure, code, monkeypatch):
    raw = FTYP + DATA + movie(START)
    calls = []

    def read(start, end):
        calls.append((start, end))
        if failure == 'io':
            raise media.ProbeError(code)
        yield raw[:-1]

    monkeypatch.setattr(media, '_probe', lambda *a, **k: pytest.fail('retried failed IO'))
    with pytest.raises(media.ProbeError, match=code):
        media.qualification_probe(None, len(raw), read, lambda: failure == 'cancel')
    assert len(calls) == (0 if failure == 'cancel' else 1)
    assert media._LANE.acquire(blocking=False)
    media._LANE.release()


@pytest.mark.parametrize('extension,faststart', [('mp4', True), ('m4v', False)])
def test_optional_local_ffmpeg_movie_matches_independent_demux(tmp_path, extension, faststart):
    ffmpeg, ffprobe = shutil.which('ffmpeg'), shutil.which('ffprobe')
    if not ffmpeg or not ffprobe:
        pytest.skip('Optional local reference demuxers unavailable')
    path = tmp_path / ('fixture.' + extension)
    args = [ffmpeg, '-v', 'error', '-f', 'lavfi', '-i', 'color=s=160x96:r=1',
            '-f', 'lavfi', '-i', 'anullsrc=cl=stereo:r=48000', '-t', '301', '-threads', '1',
            '-c:v', 'mpeg4', '-c:a', 'aac']
    subprocess.run(args + (['-movflags', '+faststart'] if faststart else []) + [str(path)],
                   check=True, timeout=20)
    raw = path.read_bytes()
    result = media.qualification_probe(None, len(raw), lambda start, end: [raw[start:end + 1]])
    reference = json.loads(subprocess.check_output([ffprobe, '-v', 'error', '-show_entries',
        'format=duration:stream=codec_type,codec_name,width,height', '-of', 'json', str(path)], timeout=20))
    assert result['duration'] == pytest.approx(float(reference['format']['duration']))
    assert result['streams'][0] == reference['streams'][0]
    assert result['streams'][1]['codec_type'] == 'audio'
    assert result['read_bytes'] < len(raw)
