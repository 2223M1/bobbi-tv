"""Synthetic in-memory metadata only. No device, provider or external demuxer."""
import json
import struct

import pytest

from test_matroska_qualification import chapters, dolby_mapping, elem, head, info, integer, track
from bobbi_core import matroska_pack as pack
from bobbi_core import matroska_qualification as mkv
from bobbi_core import media_probe as media
from bobbi_core.release_media_profile import checked_profile, same_main_media


# HEVC parameter sets generated locally from a one-second 384x216 solid
# colour source, 24000/1001, libx265 Main 10. No picture or audio samples.
HVCC = bytes.fromhex('0102200000009000000000003cf000fcfdfafa00000f')
VPS = bytes.fromhex('40010c01ffff02200000030090000003000003003c959409')
SPS = bytes.fromhex('42010102200000030090000003000003003ca00c080e1f2b6595952930bc05a02000007d20000bb801')
PPS = bytes.fromhex('4401c073c189')
SEI = b'\x4e\x01\x05\x10' + bytes(range(16)) + b'\x80'


def configuration(units=(VPS, SPS, PPS, SEI), prefix=HVCC):
    return prefix + bytes([len(units)]) + b''.join(
        struct.pack('>BHH', value[0] >> 1, 1, len(value)) + value for value in units)


def video(private=configuration(), duration=41708333, width=384, extra=b'', display=b''):
    fields = elem(0x63a2, private) + extra
    if duration is not None:
        fields += integer(0x23e383, duration)
    return track(b'V_MPEGH/ISO/HEVC', width, 216, fields, display)


def flac(rate=48000, channels=2, depth=24):
    flags = (rate << 44) | ((channels - 1) << 41) | ((depth - 1) << 36) | 48000000
    return b'fLaC\x80\x00\x00\x22' + struct.pack('>HH', 4096, 4096) + bytes(6) + flags.to_bytes(8, 'big') + bytes(16)


def audio(number=2, codec=b'A_FLAC', private=flac(), title=b'Main Audio', default=None,
          language=b'jpn', ietf=b'ja', channels=2, rate=48000, depth=24, extra=b''):
    fields = elem(0xb5, struct.pack('>f', rate)) + integer(0x9f, channels)
    if depth is not None:
        fields += integer(0x6264, depth)
    entry = integer(0xd7, number) + integer(0x83, 2) + elem(0x86, codec) + elem(0x536e, title)
    if default is not None:
        entry += integer(0x88, default)
    if language is not None:
        entry += elem(0x22b59c, language)
    if ietf is not None:
        entry += elem(0x22b59d, ietf)
    return elem(0xae, entry + elem(0x63a2, private) + elem(0xe1, fields) + extra)


def commentary(**changes):
    values = dict(number=3, codec=b'A_AAC', private=b'\x11\x90', title=b'Commentary', default=0, depth=None)
    return audio(**dict(values, **changes))


def probe(tracks, monkeypatch=None):
    metadata = info(1000) + elem(mkv.TRACKS, tracks) + chapters()
    cluster_size = 1024**3
    segment = metadata + head(mkv.CLUSTER, cluster_size)
    prefix = elem(mkv.EBML, elem(0x4282, b'matroska')) + head(mkv.SEGMENT, len(segment) + cluster_size) + segment
    calls = []

    def read(start, end):
        calls.append((start, end))
        assert (start, end) == (0, 16383)
        yield prefix.ljust(16384, b'\0')

    if monkeypatch is not None:
        monkeypatch.setattr(media, '_probe', lambda *a, **kw: pytest.fail('external demux requested'))
    result = media.qualification_probe(None, len(prefix) + cluster_size, read)
    assert result['requests'] == len(calls) == 1 and result['read_bytes'] == 16384
    assert result['method'] == 'matroska_container_header' and result['coverage'] == 'prefix_to_first_cluster'
    assert result['duration'] == 1000 and result['chapters_checked'] and 'media_profile' not in result
    return result


@pytest.mark.parametrize('extra', [commentary(), commentary(title=b'Commentary Track 1'),
                                    commentary(title=b'', extra=integer(0x55af, 1))])
def test_only_explicit_commentary_can_differ_without_extra_io_or_exported_track_text(extra, monkeypatch):
    subtitle = elem(0xae, integer(0xd7, 4) + integer(0x83, 17) + elem(0x86, b'S_HDMV/PGS')
                    + elem(0x6d80, elem(0x6240, elem(0x5034))))
    first = checked_profile(probe(video() + audio() + extra + subtitle, monkeypatch)['pack_profile'])
    second = checked_profile(probe(video() + audio() + subtitle)['pack_profile'])
    assert first['commentary_count'] == 1 and second['commentary_count'] == 0
    assert first['streams_sha256'] != second['streams_sha256'] and same_main_media(first, second)
    assert first['video'] == dict(codec='hevc', width=384, height=216, pixel_format='yuv420p10le',
                                  transfer='not_reported', primaries='not_reported', frame_rate=[24000, 1001])
    assert first['main_audio'] == dict(codec='flac', sample_rate=48000, channels=2,
                                       layout='stereo', bits=24, language='jpn')
    assert 'Commentary' not in json.dumps(first) and 'Main Audio' not in json.dumps(first)


def test_projection_does_not_consume_another_element_or_range():
    def forbidden(*args):
        pytest.fail('unexpected IO')
    budget = media.RangeBudget(10**9, forbidden, lambda: False)
    headers = mkv.Headers(budget, 0, native=True)
    headers.tracks(video() + audio() + commentary())
    before = headers.elements
    headers.element_limit = before
    assert pack.pack_profile(headers)['commentary_count'] == 1
    assert before == headers.elements and budget.count == budget.requests == 0


def test_complete_final_flac_comments_and_limited_range_preserve_known_facts():
    private = flac()[:4] + b'\0' + flac()[5:] + b'\x84\0\0\x08' + bytes(8)
    limited = video(display=elem(0x55b0, integer(0x55b9, 1)))
    extra = commentary(private=b'\x11\x90\x56\xe5\0')
    assert probe(limited + audio(private=private) + extra)['pack_profile']['commentary_count'] == 1


@pytest.mark.parametrize('main', [
    audio(language=None), audio(language=b'und'), audio(ietf=b'en'), audio(default=0),
    audio(title=b'Commentary'), audio(extra=integer(0x55af, 1)), audio(extra=integer(0xb9, 0)),
    audio(extra=integer(0x55ac, 1)), audio(channels=1), audio(depth=16), audio(depth=None),
    audio(rate=44100), audio(private=flac()[:-1]), audio(private=b''), audio(codec=b'A_UNKNOWN'),
    audio(private=flac() + b'garbage'), audio(private=flac()[:4] + b'\0' + flac()[5:]),
], ids=lambda value: 'audio-' + str(len(value)))
def test_missing_or_inconsistent_primary_facts_only_withhold_pack_profile(main):
    assert 'pack_profile' not in probe(video() + main)


@pytest.mark.parametrize('extra', [
    commentary(title=b''), commentary(title=b'No Commentary'), commentary(title=b'Dub'),
    commentary(default=1), commentary(default=None), commentary(extra=integer(0xb9, 0)),
    commentary(codec=b'A_UNKNOWN'), commentary(private=b''), commentary(private=b'\x12\x10'),
    commentary(private=b'\x11\x90\x01'),
    audio(number=3), commentary(title=b'\xff'),
], ids=lambda value: 'extra-' + str(len(value)))
def test_ambiguous_or_unrecognised_additional_track_cannot_disappear(extra):
    assert 'pack_profile' not in probe(video() + audio() + extra)


@pytest.mark.parametrize('variant', [
    video(private=b''), video(width=386), video(display=integer(0x9a, 1)), video(duration=None),
    video(duration=41666667), video(extra=dolby_mapping()), video(display=integer(0x54b0, 768)),
    video(display=elem(0x55b0, integer(0x55b9, 2))), video(extra=elem(0x234e7a, struct.pack('>f', .5))),
    video(configuration((VPS[:5], SPS, PPS))), video(configuration((VPS, SPS, PPS[:3]))),
    video(configuration((SPS, PPS))), video(configuration((VPS, SPS, SPS, PPS))),
    video(configuration((VPS, SPS[:-2], PPS))), video(configuration((VPS, SPS, PPS))[:-1]),
    video(configuration(prefix=HVCC[:17] + b'\xf8' + HVCC[18:])),
    video(configuration((VPS, SPS, PPS, b'\x4e\x01'))),
    video(configuration((VPS, SPS, PPS, b'\x4e\x01\x05' + b'\xff' * 20 + b'\x80'))),
    video(configuration((VPS, SPS, PPS, b'\x4e\x01\x90\x04' + bytes(4) + b'\x80'))),
], ids=lambda value: 'video-' + str(len(value)))
def test_partial_or_conflicting_codec_headers_never_upgrade_or_break_normal_qualification(variant):
    assert 'pack_profile' not in probe(variant + audio())


def test_native_profile_does_not_equate_real_language_and_bit_depth_changes():
    plain = probe(video() + audio())['pack_profile']
    english = probe(video() + audio(language=b'eng', ietf=b'en'))['pack_profile']
    smaller = probe(video() + audio(depth=16, private=flac(depth=16)))['pack_profile']
    assert not same_main_media(plain, english) and not same_main_media(plain, smaller)
