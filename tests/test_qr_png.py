"""Check the actual RGB bytes Kodi will see without an image library."""
import struct
import zlib

import pytest

from bobbi_platform._vendor import segno
from bobbi_platform.qr import write_png


@pytest.mark.parametrize('value,scale,border,micro', [
    ('https://115.com/scan/synthetic-test', 10, 4, False),
    ('http://192.168.1.10:8081/manage#synthetic', 20, 4, False),
    ('123', 1, 0, True),
    ('456', 2, 2, True),
])
def test_truecolour_png_matches_every_qr_module(tmp_path, value, scale, border, micro):
    target = tmp_path / 'image.png'
    write_png(value, target, scale=scale, border=border, micro=micro)
    raw = target.read_bytes()
    assert raw[:8] == b'\x89PNG\r\n\x1a\n'
    chunks = {}
    pos = 8
    for expected in (b'IHDR', b'IDAT', b'IEND'):
        size, kind = struct.unpack_from('>I4s', raw, pos)
        assert kind == expected
        end = pos + 8 + size
        assert zlib.crc32(raw[pos + 4:end]) == struct.unpack_from('>I', raw, end)[0]
        chunks[kind] = raw[pos + 8:end]
        pos = end + 4
    assert pos == len(raw) and chunks[b'IEND'] == b''
    matrix = segno.make(value, micro=micro).matrix
    side = (len(matrix) + 2 * border) * scale
    assert struct.unpack('>IIBBBBB', chunks[b'IHDR']) == (side, side, 8, 2, 0, 0, 0)
    raster = zlib.decompress(chunks[b'IDAT'])
    assert len(raster) == side * (1 + 3 * side)
    for y in range(side):
        row = y * (1 + 3 * side)
        assert raster[row] == 0
        my = y // scale - border
        for mx in range(-border, len(matrix) + border):
            black = 0 <= my < len(matrix) and 0 <= mx < len(matrix) and matrix[my][mx]
            start = row + 1 + 3 * scale * (mx + border)
            assert raster[start:start + 3 * scale] == (b'\x00' if black else b'\xff') * (3 * scale)
