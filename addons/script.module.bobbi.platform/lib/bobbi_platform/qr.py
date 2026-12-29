"""Public QR code rendering interface backed by bobbi_platform's pinned Segno."""
from pathlib import Path
import struct
import zlib


def _chunk(kind, data):
    crc = zlib.crc32(data, zlib.crc32(kind))
    return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', crc)


def _rgb_png(code, scale, border):
    """Kodi's texture loader needs RGB8 even for two-colour QR symbols."""
    width, height = code.symbol_size(scale=scale, border=border)
    header = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    colours = (b'\xff' * (3 * scale), b'\x00' * (3 * scale))
    encoder = zlib.compressobj()
    pixels = bytearray()
    # Expand one module row at a time, including Segno's quiet zone.
    for modules in code.matrix_iter(border=border):
        row = b'\x00' + b''.join(colours[bit] for bit in modules)  # No PNG filter.
        for _ in range(scale):
            pixels.extend(encoder.compress(row))
    pixels.extend(encoder.flush())
    return (b'\x89PNG\r\n\x1a\n' + _chunk(b'IHDR', header)
            + _chunk(b'IDAT', pixels) + _chunk(b'IEND', b''))


def write_png(content, destination, *, scale=10, border=4, micro=False):
    """Render an opaque, truecolour QR PNG without external image libraries."""
    if type(content) is not str or not 0 < len(content) <= 4096 or '\x00' in content:
        raise ValueError('QR_CONTENT_INVALID')
    if (type(scale) is not int or not 1 <= scale <= 64
            or type(border) is not int or not 0 <= border <= 16
            or type(micro) is not bool):
        raise ValueError('QR_PARAMETERS_INVALID')
    target = Path(destination)
    target.parent.mkdir(parents=True, exist_ok=True)
    from ._vendor import segno
    code = segno.make(content, micro=micro)
    target.write_bytes(_rgb_png(code, scale, border))
    return str(target)
