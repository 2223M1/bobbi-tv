"""MP4 hints use only the bytes already requested for Kodi's normal opening."""
from struct import pack

import pytest

from test_bobbi_torrent_adapter import Clock, Response, Session
from bobbi_torrent.mp4 import movie_header
from bobbi_torrent.opening import MIB, SelectedOpening


def box(kind, body, wide=False):
    if wide:
        return pack('>I4sQ', 1, kind, len(body)+16) + body
    return pack('>I4s', len(body)+8, kind) + body


def mvhd(version=0, scale=1000, duration=1420043):
    dates = bytes(16 if version else 8)
    return box(b'mvhd', bytes([version, 0, 0, 0]) + dates
               + pack('>IQ' if version else '>II', scale, duration) + bytes(80))


FTYP = box(b'ftyp', b'isom' + bytes(20))
MOOV = box(b'moov', mvhd())


@pytest.mark.parametrize('version', [0, 1])
def test_front_movie_header(version):
    data = FTYP + box(b'moov', mvhd(version), wide=True) + box(b'mdat', bytes(20))
    assert movie_header(data, len(data)) == (1420.043, None)


@pytest.mark.parametrize('bad', [
    box(b'mdat', MOOV), box(b'free', MOOV), box(b'moov', box(b'trak', mvhd())),
    box(b'moov', mvhd() + mvhd()), box(b'moov', mvhd(scale=0)),
    box(b'moov', mvhd(version=2)), box(b'moov', mvhd(duration=1)),
    box(b'moov', mvhd(duration=604800001)), box(b'moov', mvhd(scale=10000, duration=2**32-1)),
    box(b'moov', mvhd(version=1, duration=2**64-1)), box(b'moov', mvhd()[:-1]),
    MOOV[:-1], pack('>I4sQ', 1, b'mdat', 2**64-1) + MOOV,
    pack('>I4s', 0, b'mdat') + MOOV, pack('>I4s', 7, b'mdat') + MOOV,
])
def test_bad_or_embedded_movie_header_is_unknown(bad):
    data = FTYP + bad
    assert movie_header(data, len(data)) == (None, None)


@pytest.mark.parametrize('speed,valid,expected', [(190000, True, 3), (190000, False, 2), (4*MIB, True, 2)])
def test_tail_movie_offset_inside_existing_read_only(speed, valid, expected):
    length, moov = 374498736, 373522330
    # Real layout. The moov header is 72,170 bytes into the existing tail.
    before = FTYP + box(b'free', b'')
    start = before + pack('>I4s', (moov if valid else length)-len(before), b'mdat')
    movie = pack('>I4s', length-moov, b'moov') + mvhd()
    movie += pack('>I4s', length-moov-len(movie), b'trak')
    clock, calls = Clock(), []

    class Media(Session):
        def get(self, url, **options):
            first, last = map(int, options['headers']['Range'][6:].split('-'))
            calls.append((first, last))

            class Body(Response):
                def iter_content(self, chunk_size):
                    for offset in range(first, last+1, chunk_size):
                        part = bytearray(min(chunk_size, last+1-offset))
                        if offset == 0:
                            part[:len(start)] = start
                        if offset <= moov < offset + len(part):
                            part[moov-offset:moov-offset+len(movie)] = movie
                        clock.now += len(part)/speed
                        yield part

            body = Body(b'', 206)
            body.headers = {'Content-Range': f'bytes {first}-{last}/{length}'}
            return body

    opening = SelectedOpening('http://127.0.0.1/stream/example', length, 524288, 90, lambda: Media([]), clock)
    with opening:
        assert opening.done.wait(2) and opening.snapshot()[0]
    assert calls[:2] == [(0, MIB-1), (length-MIB, length-1)]
    assert len(calls) == expected
    if expected == 3:
        assert calls[2][0] == MIB and calls[2][1] < length-MIB
